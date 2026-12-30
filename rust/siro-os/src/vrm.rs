use crate::vrma::MotionController;
use bytemuck::{Pod, Zeroable};
use eframe::egui_wgpu;
use eframe::wgpu;
use glam::{Mat4, Quat, Vec3};
use std::collections::HashMap;
use std::path::Path;

const MAX_JOINTS: usize = 256;
const MSAA_SAMPLES: u32 = 4;

#[repr(C)]
#[derive(Copy, Clone, Pod, Zeroable)]
struct VrmVertex {
    position: [f32; 3],
    normal: [f32; 3],
    uv: [f32; 2],
    joints: [u32; 4],
    weights: [f32; 4],
}

#[repr(C)]
#[derive(Copy, Clone, Pod, Zeroable)]
struct CameraUniform {
    view_proj: [[f32; 4]; 4],
    camera_pos: [f32; 4],
    light_dir: [f32; 4],
    rim_color: [f32; 4],
}

#[repr(C)]
#[derive(Copy, Clone, Pod, Zeroable)]
struct MaterialUniform {
    base_color: [f32; 4],
    shade_color: [f32; 4],
    outline_color: [f32; 4],
    params0: [f32; 4], // [alpha_cutoff, is_mask, is_blend, outline_width]
    params1: [f32; 4], // [shading_shift, shading_toony, gi_equalization, is_skin]
}

#[derive(Clone, Debug)]
struct MToonMeta {
    shade_color: [f32; 3],
    shade_tex_index: Option<usize>,
    shading_shift: f32,
    shading_toony: f32,
    gi_equalization: f32,
    outline_width: f32,
    outline_color: [f32; 3],
    outline_lighting_mix: f32,
}

impl Default for MToonMeta {
    fn default() -> Self {
        Self {
            shade_color: [0.90, 0.82, 0.86],
            shade_tex_index: None,
            shading_shift: -0.05,
            shading_toony: 0.90,
            gi_equalization: 0.90,
            outline_width: 0.0,
            outline_color: [0.06, 0.01, 0.015],
            outline_lighting_mix: 0.0,
        }
    }
}

struct NodeRest {
    parent: Option<usize>,
    translation: Vec3,
    rotation: Quat,
    scale: Vec3,
    world_rest_rot: Quat,
    parent_world_rest_rot: Quat,
}

struct MorphData {
    base_vertices: Vec<VrmVertex>,
    work_vertices: Vec<VrmVertex>,
    /// Map from expression name (e.g. "blink", "aa", "happy") -> Vec<(vertex_idx, dx, dy, dz)>
    deltas_by_expr: HashMap<String, Vec<(usize, [f32; 3])>>,
}

struct GpuPrimitive {
    vertex_buf: wgpu::Buffer,
    index_buf: wgpu::Buffer,
    index_count: u32,
    material_bind_group: wgpu::BindGroup,
    is_mask: bool,
    is_blend: bool,
    double_sided: bool,
    has_outline: bool,
    morph: Option<MorphData>,
}

pub struct VrmRenderer {
    opaque_cull_pipeline: wgpu::RenderPipeline,
    opaque_nocull_pipeline: wgpu::RenderPipeline,
    mask_cull_pipeline: wgpu::RenderPipeline,
    mask_nocull_pipeline: wgpu::RenderPipeline,
    blend_cull_pipeline: wgpu::RenderPipeline,
    blend_nocull_pipeline: wgpu::RenderPipeline,
    outline_pipeline: wgpu::RenderPipeline,
    scene_bind_group: wgpu::BindGroup,
    camera_buf: wgpu::Buffer,
    joints_buf: wgpu::Buffer,
    primitives: Vec<GpuPrimitive>,
    nodes: Vec<NodeRest>,
    skin_joints: Vec<usize>,
    inverse_bind_mats: Vec<Mat4>,
    human_bones: HashMap<String, usize>,
    motions: MotionController,
    msaa_tex: Option<wgpu::Texture>,
    msaa_view: Option<wgpu::TextureView>,
    color_tex: Option<wgpu::Texture>,
    color_view: Option<wgpu::TextureView>,
    depth_view: Option<wgpu::TextureView>,
    egui_tex_id: Option<egui::TextureId>,
    tex_size: (u32, u32),
    look_target_yaw: f32,
    look_target_pitch: f32,
    look_current_yaw: f32,
    look_current_pitch: f32,
    look_last_active: f32,
    last_frame_time: f32,
}

/// Vertical extent that must stay visible: soles (with toes toward the camera) to raised hands.
const BODY_BOTTOM_M: f32 = -0.06;
const BODY_TOP_M: f32 = 1.84;
/// Half of the width SIRO needs, gesturing arms included.
const BODY_HALF_WIDTH_M: f32 = 0.48;

/// Visible height (m) and camera centre that keep the whole body between the top and bottom
/// UI bands, given as fractions of the view height.
fn stage_frame(aspect: f32, top_inset: f32, bottom_inset: f32) -> (f32, f32) {
    let usable = (1.0 - top_inset - bottom_inset).max(0.3);
    let visible_height = ((BODY_TOP_M - BODY_BOTTOM_M) / usable).max(1.15 / aspect.max(0.35));
    let center_y = BODY_BOTTOM_M + visible_height * (0.5 - bottom_inset);
    (visible_height, center_y)
}

/// Half of the body's on-screen width, in the same units as `screen`.
pub fn body_half_width(screen: egui::Vec2, top_px: f32, bottom_px: f32) -> f32 {
    let h = screen.y.max(1.0);
    let (visible_height, _) = stage_frame(screen.x / h, top_px / h, bottom_px / h);
    BODY_HALF_WIDTH_M / visible_height * h
}

impl VrmRenderer {
    pub fn load(
        path: &Path,
        motions_dir: Option<&Path>,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
    ) -> Result<Self, String> {
        let (doc, buffers, images) = gltf::import(path)
            .map_err(|e| format!("failed to import VRM {}: {e}", path.display()))?;

        let (human_bones, expr_bindings, mtoon_metas) = parse_vrm_metadata(path);
        let motions = match motions_dir {
            Some(dir) if dir.is_dir() => MotionController::load_dir(dir),
            _ => MotionController::load_dir(Path::new("")),
        };

        // Map mesh_index -> expr_name -> (morph_target_index, weight_scale)
        let mut node_to_mesh: HashMap<usize, usize> = HashMap::new();
        for node in doc.nodes() {
            if let Some(m) = node.mesh() {
                node_to_mesh.insert(node.index(), m.index());
            }
        }
        let mut mesh_expr_targets: HashMap<usize, Vec<(String, usize, f32)>> = HashMap::new();
        for (expr_name, binds) in &expr_bindings {
            for &(node_idx, target_idx, weight_scale) in binds {
                if let Some(&mesh_idx) = node_to_mesh.get(&node_idx) {
                    mesh_expr_targets
                        .entry(mesh_idx)
                        .or_default()
                        .push((expr_name.clone(), target_idx, weight_scale));
                }
            }
        }

        // Build node hierarchy & rest transforms
        let node_count = doc.nodes().len();
        let mut parents: Vec<Option<usize>> = vec![None; node_count];
        for node in doc.nodes() {
            for child in node.children() {
                parents[child.index()] = Some(node.index());
            }
        }
        let mut nodes: Vec<NodeRest> = doc
            .nodes()
            .map(|n| {
                let (t, r, s) = n.transform().decomposed();
                NodeRest {
                    parent: parents[n.index()],
                    translation: Vec3::from(t),
                    rotation: Quat::from_xyzw(r[0], r[1], r[2], r[3]).normalize(),
                    scale: Vec3::from(s),
                    world_rest_rot: Quat::IDENTITY,
                    parent_world_rest_rot: Quat::IDENTITY,
                }
            })
            .collect();

        let mut rest_world_rot = vec![Quat::IDENTITY; node_count];
        let mut computed = vec![false; node_count];
        for i in 0..node_count {
            compute_rest_rot(i, &nodes, &mut rest_world_rot, &mut computed);
        }
        for i in 0..node_count {
            nodes[i].world_rest_rot = rest_world_rot[i];
            nodes[i].parent_world_rest_rot = match nodes[i].parent {
                Some(p) => rest_world_rot[p],
                None => Quat::IDENTITY,
            };
        }

        // Read skin joints & inverse bind matrices
        let mut skin_joints = Vec::new();
        let mut inverse_bind_mats = Vec::new();
        if let Some(skin) = doc.skins().next() {
            for j in skin.joints() {
                skin_joints.push(j.index());
            }
            let reader = skin.reader(|b| Some(&buffers[b.index()].0[..]));
            if let Some(ibms) = reader.read_inverse_bind_matrices() {
                for m in ibms {
                    inverse_bind_mats.push(Mat4::from_cols_array_2d(&m));
                }
            }
        }
        while inverse_bind_mats.len() < skin_joints.len() {
            inverse_bind_mats.push(Mat4::IDENTITY);
        }

        // Shader & bind group layouts
        let shader = device.create_shader_module(wgpu::ShaderModuleDescriptor {
            label: Some("vrm_shader"),
            source: wgpu::ShaderSource::Wgsl(include_str!("vrm.wgsl").into()),
        });

        let scene_bgl = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("vrm_scene_bgl"),
            entries: &[
                wgpu::BindGroupLayoutEntry {
                    binding: 0,
                    visibility: wgpu::ShaderStages::VERTEX_FRAGMENT,
                    ty: wgpu::BindingType::Buffer {
                        ty: wgpu::BufferBindingType::Uniform,
                        has_dynamic_offset: false,
                        min_binding_size: None,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 1,
                    visibility: wgpu::ShaderStages::VERTEX,
                    ty: wgpu::BindingType::Buffer {
                        ty: wgpu::BufferBindingType::Storage { read_only: true },
                        has_dynamic_offset: false,
                        min_binding_size: None,
                    },
                    count: None,
                },
            ],
        });

        let mat_bgl = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("vrm_mat_bgl"),
            entries: &[
                wgpu::BindGroupLayoutEntry {
                    binding: 0,
                    visibility: wgpu::ShaderStages::VERTEX_FRAGMENT,
                    ty: wgpu::BindingType::Buffer {
                        ty: wgpu::BufferBindingType::Uniform,
                        has_dynamic_offset: false,
                        min_binding_size: None,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 1,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Texture {
                        sample_type: wgpu::TextureSampleType::Float { filterable: true },
                        view_dimension: wgpu::TextureViewDimension::D2,
                        multisampled: false,
                    },
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 2,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Sampler(wgpu::SamplerBindingType::Filtering),
                    count: None,
                },
                wgpu::BindGroupLayoutEntry {
                    binding: 3,
                    visibility: wgpu::ShaderStages::FRAGMENT,
                    ty: wgpu::BindingType::Texture {
                        sample_type: wgpu::TextureSampleType::Float { filterable: true },
                        view_dimension: wgpu::TextureViewDimension::D2,
                        multisampled: false,
                    },
                    count: None,
                },
            ],
        });

        let pipeline_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("vrm_pipeline_layout"),
            bind_group_layouts: &[&scene_bgl, &mat_bgl],
            push_constant_ranges: &[],
        });

        let target_format = wgpu::TextureFormat::Rgba8UnormSrgb;
        let opaque_cull_pipeline = build_pipeline(
            device,
            &pipeline_layout,
            &shader,
            target_format,
            false,
            false,
            true,
        );
        let opaque_nocull_pipeline = build_pipeline(
            device,
            &pipeline_layout,
            &shader,
            target_format,
            false,
            false,
            false,
        );
        let mask_cull_pipeline = build_pipeline(
            device,
            &pipeline_layout,
            &shader,
            target_format,
            false,
            true,
            true,
        );
        let mask_nocull_pipeline = build_pipeline(
            device,
            &pipeline_layout,
            &shader,
            target_format,
            false,
            true,
            false,
        );
        let blend_cull_pipeline = build_pipeline(
            device,
            &pipeline_layout,
            &shader,
            target_format,
            true,
            false,
            true,
        );
        let blend_nocull_pipeline = build_pipeline(
            device,
            &pipeline_layout,
            &shader,
            target_format,
            true,
            false,
            false,
        );
        let outline_pipeline = build_outline_pipeline(device, &pipeline_layout, &shader, target_format);

        let init_cam = CameraUniform {
            view_proj: Mat4::IDENTITY.to_cols_array_2d(),
            camera_pos: [0.0, 1.38, 1.55, 1.0],
            light_dir: [0.34, 0.55, 0.76, 0.0],
            rim_color: [0.85, 0.90, 0.98, 0.03],
        };
        let camera_buf = device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("vrm_camera_buf"),
            size: std::mem::size_of::<CameraUniform>() as u64,
            usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });
        queue.write_buffer(&camera_buf, 0, bytemuck::bytes_of(&init_cam));

        let init_joints = vec![Mat4::IDENTITY.to_cols_array_2d(); MAX_JOINTS];
        let joints_buf = device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("vrm_joints_buf"),
            size: (MAX_JOINTS * std::mem::size_of::<[[f32; 4]; 4]>()) as u64,
            usage: wgpu::BufferUsages::STORAGE | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });
        queue.write_buffer(&joints_buf, 0, bytemuck::cast_slice(&init_joints));

        let scene_bind_group = device.create_bind_group(&wgpu::BindGroupDescriptor {
            label: Some("vrm_scene_bg"),
            layout: &scene_bgl,
            entries: &[
                wgpu::BindGroupEntry {
                    binding: 0,
                    resource: camera_buf.as_entire_binding(),
                },
                wgpu::BindGroupEntry {
                    binding: 1,
                    resource: joints_buf.as_entire_binding(),
                },
            ],
        });

        // Upload textures (downsample textures > 1024px to save GPU/RAM footprint)
        let sampler = device.create_sampler(&wgpu::SamplerDescriptor {
            label: Some("vrm_sampler"),
            address_mode_u: wgpu::AddressMode::Repeat,
            address_mode_v: wgpu::AddressMode::Repeat,
            mag_filter: wgpu::FilterMode::Linear,
            min_filter: wgpu::FilterMode::Linear,
            ..Default::default()
        });

        let fallback_view = upload_rgba_texture(device, queue, 1, 1, &[255, 255, 255, 255]);
        let mut gpu_image_views: Vec<wgpu::TextureView> = Vec::with_capacity(images.len());
        for img in &images {
            let (tw, th, rgba) = image_data_to_capped_rgba8(img, 1024);
            gpu_image_views.push(upload_rgba_texture(device, queue, tw, th, &rgba));
        }

        // Map glTF texture index -> image index for shadeMultiplyTexture lookup
        let tex_to_img: Vec<usize> = doc.textures().map(|t| t.source().index()).collect();

        // Materials
        let mut mat_entries: Vec<(wgpu::BindGroup, bool, bool, bool, bool)> = Vec::new();
        for (mat_i, material) in doc.materials().enumerate() {
            let pbr = material.pbr_metallic_roughness();
            let base_color = pbr.base_color_factor();
            let alpha_mode = material.alpha_mode();
            let is_mask = matches!(alpha_mode, gltf::material::AlphaMode::Mask);
            let is_blend = matches!(alpha_mode, gltf::material::AlphaMode::Blend);
            let alpha_cutoff = material.alpha_cutoff().unwrap_or(0.5);
            let double_sided = material.double_sided();
            let mat_name = material.name().unwrap_or("").to_ascii_lowercase();
            let is_skin = mat_name.contains("skin") || mat_name.contains("face_00");
            let meta = mtoon_metas.get(mat_i).cloned().unwrap_or_default();

            let base_view = pbr
                .base_color_texture()
                .and_then(|info| gpu_image_views.get(info.texture().source().index()))
                .unwrap_or(&fallback_view);
            let shade_view = meta
                .shade_tex_index
                .and_then(|tid| tex_to_img.get(tid).copied())
                .and_then(|img_i| gpu_image_views.get(img_i))
                .unwrap_or(base_view);

            let has_outline = !is_blend && meta.outline_width > 0.00001;
            let mat_uniform = MaterialUniform {
                base_color,
                shade_color: [
                    meta.shade_color[0],
                    meta.shade_color[1],
                    meta.shade_color[2],
                    1.0,
                ],
                outline_color: [
                    meta.outline_color[0],
                    meta.outline_color[1],
                    meta.outline_color[2],
                    meta.outline_lighting_mix,
                ],
                params0: [
                    alpha_cutoff,
                    if is_mask { 1.0 } else { 0.0 },
                    if is_blend { 1.0 } else { 0.0 },
                    meta.outline_width,
                ],
                params1: [
                    meta.shading_shift,
                    meta.shading_toony,
                    meta.gi_equalization,
                    if is_skin { 1.0 } else { 0.0 },
                ],
            };
            let mat_buf = device.create_buffer(&wgpu::BufferDescriptor {
                label: Some("vrm_mat_buf"),
                size: std::mem::size_of::<MaterialUniform>() as u64,
                usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
                mapped_at_creation: false,
            });
            queue.write_buffer(&mat_buf, 0, bytemuck::bytes_of(&mat_uniform));

            let bg = device.create_bind_group(&wgpu::BindGroupDescriptor {
                label: Some("vrm_mat_bg"),
                layout: &mat_bgl,
                entries: &[
                    wgpu::BindGroupEntry {
                        binding: 0,
                        resource: mat_buf.as_entire_binding(),
                    },
                    wgpu::BindGroupEntry {
                        binding: 1,
                        resource: wgpu::BindingResource::TextureView(base_view),
                    },
                    wgpu::BindGroupEntry {
                        binding: 2,
                        resource: wgpu::BindingResource::Sampler(&sampler),
                    },
                    wgpu::BindGroupEntry {
                        binding: 3,
                        resource: wgpu::BindingResource::TextureView(shade_view),
                    },
                ],
            });
            mat_entries.push((bg, is_mask, is_blend, double_sided, has_outline));
        }

        // Build meshes + sparse morph target deltas for Face expressions
        let mut primitives = Vec::new();
        for mesh in doc.meshes() {
            let expr_list = mesh_expr_targets.get(&mesh.index());
            for prim in mesh.primitives() {
                let reader = prim.reader(|b| Some(&buffers[b.index()].0[..]));
                let Some(positions) = reader.read_positions() else {
                    continue;
                };
                let pos_vec: Vec<[f32; 3]> = positions.collect();
                let norm_vec: Vec<[f32; 3]> = reader
                    .read_normals()
                    .map(|it| it.collect())
                    .unwrap_or_else(|| vec![[0.0, 1.0, 0.0]; pos_vec.len()]);
                let uv_vec: Vec<[f32; 2]> = reader
                    .read_tex_coords(0)
                    .map(|tc| tc.into_f32().collect())
                    .unwrap_or_else(|| vec![[0.0, 0.0]; pos_vec.len()]);
                let joints_vec: Vec<[u32; 4]> = reader
                    .read_joints(0)
                    .map(|j| {
                        j.into_u16()
                            .map(|v| [v[0] as u32, v[1] as u32, v[2] as u32, v[3] as u32])
                            .collect()
                    })
                    .unwrap_or_else(|| vec![[0, 0, 0, 0]; pos_vec.len()]);
                let weights_vec: Vec<[f32; 4]> = reader
                    .read_weights(0)
                    .map(|w| w.into_f32().collect())
                    .unwrap_or_else(|| vec![[0.0, 0.0, 0.0, 0.0]; pos_vec.len()]);

                let vertices: Vec<VrmVertex> = (0..pos_vec.len())
                    .map(|i| VrmVertex {
                        position: pos_vec[i],
                        normal: norm_vec[i],
                        uv: uv_vec[i],
                        joints: joints_vec[i],
                        weights: weights_vec[i],
                    })
                    .collect();

                let indices: Vec<u32> = reader
                    .read_indices()
                    .map(|idx| idx.into_u32().collect())
                    .unwrap_or_else(|| (0..vertices.len() as u32).collect());

                // Extract sparse non-zero morph deltas for mapped VRM preset expressions
                let morph = if let Some(exprs) = expr_list {
                    let all_targets: Vec<Vec<[f32; 3]>> = reader
                        .read_morph_targets()
                        .map(|(pos_it, _, _)| {
                            pos_it
                                .map(|it| it.collect::<Vec<[f32; 3]>>())
                                .unwrap_or_default()
                        })
                        .collect();
                    let mut deltas_by_expr: HashMap<String, Vec<(usize, [f32; 3])>> =
                        HashMap::new();
                    for (expr_name, target_idx, weight_scale) in exprs {
                        if let Some(target_pos) = all_targets.get(*target_idx) {
                            let entry = deltas_by_expr.entry(expr_name.clone()).or_default();
                            for (vi, d) in target_pos.iter().enumerate() {
                                if d[0].abs() + d[1].abs() + d[2].abs() > 1e-6 {
                                    entry.push((
                                        vi,
                                        [
                                            d[0] * weight_scale,
                                            d[1] * weight_scale,
                                            d[2] * weight_scale,
                                        ],
                                    ));
                                }
                            }
                        }
                    }
                    if deltas_by_expr.is_empty() {
                        None
                    } else {
                        Some(MorphData {
                            work_vertices: vertices.clone(),
                            base_vertices: vertices.clone(),
                            deltas_by_expr,
                        })
                    }
                } else {
                    None
                };

                let vertex_buf = device.create_buffer(&wgpu::BufferDescriptor {
                    label: Some("vrm_vbuf"),
                    size: (vertices.len() * std::mem::size_of::<VrmVertex>()) as u64,
                    usage: wgpu::BufferUsages::VERTEX | wgpu::BufferUsages::COPY_DST,
                    mapped_at_creation: false,
                });
                queue.write_buffer(&vertex_buf, 0, bytemuck::cast_slice(&vertices));

                let index_buf = device.create_buffer(&wgpu::BufferDescriptor {
                    label: Some("vrm_ibuf"),
                    size: (indices.len() * std::mem::size_of::<u32>()) as u64,
                    usage: wgpu::BufferUsages::INDEX | wgpu::BufferUsages::COPY_DST,
                    mapped_at_creation: false,
                });
                queue.write_buffer(&index_buf, 0, bytemuck::cast_slice(&indices));

                let mat_idx = prim.material().index().unwrap_or(0);
                if let Some((bg, is_mask, is_blend, double_sided, has_outline)) =
                    mat_entries.get(mat_idx)
                {
                    primitives.push(GpuPrimitive {
                        vertex_buf,
                        index_buf,
                        index_count: indices.len() as u32,
                        material_bind_group: bg.clone(),
                        is_mask: *is_mask,
                        is_blend: *is_blend,
                        double_sided: *double_sided,
                        has_outline: *has_outline,
                        morph,
                    });
                }
            }
        }

        // Draw opaque & mask first, blend (eyes/lashes/brows) second
        primitives.sort_by_key(|p| p.is_blend);

        Ok(Self {
            opaque_cull_pipeline,
            opaque_nocull_pipeline,
            mask_cull_pipeline,
            mask_nocull_pipeline,
            blend_cull_pipeline,
            blend_nocull_pipeline,
            outline_pipeline,
            scene_bind_group,
            camera_buf,
            joints_buf,
            primitives,
            nodes,
            skin_joints,
            inverse_bind_mats,
            human_bones,
            motions,
            msaa_tex: None,
            msaa_view: None,
            color_tex: None,
            color_view: None,
            depth_view: None,
            egui_tex_id: None,
            tex_size: (0, 0),
            look_target_yaw: 0.0,
            look_target_pitch: 0.0,
            look_current_yaw: 0.0,
            look_current_pitch: 0.0,
            look_last_active: -10.0,
            last_frame_time: 0.0,
        })
    }

    pub fn loaded_clip_count(&self) -> usize {
        self.motions.clip_count()
    }

    pub fn perform_gesture(&mut self, name: &str, now: f32) {
        self.motions.perform(name, now);
    }

    pub fn trigger_speech_gesture(&mut self, text: &str, now: f32) {
        self.motions.trigger_for_speech_text(text, now);
    }

    pub fn set_emotion(&mut self, emotion: &str, intensity: f32) {
        self.motions.set_emotion(emotion, intensity);
    }

    pub fn is_cursor_active(&self, now: f32) -> bool {
        (now - self.look_last_active) <= 4.0
    }

    /// Updates cursor look-at target from normalized pointer coordinates relative to the stage
    /// (`nx` in `[-1, 1]` left->right, `ny` in `[-1, 1]` bottom->top, where `(0, 0)` is center).
    pub fn set_cursor_look(&mut self, nx: f32, ny: f32, now: f32) {
        // Approximate eye height in NDC on our full-body frame (eyes ~ y=1.46 vs center_y=0.88)
        let eye_ny = 0.52_f32;
        let dx = nx.clamp(-1.0, 1.0);
        let dy = (ny - eye_ny).clamp(-1.0, 1.0);
        self.look_target_yaw = dx * 0.42; // up to ~24 deg combined head+neck+eyes
        self.look_target_pitch = dy * 0.30; // positive = look UP
        self.look_last_active = now;
        crate::eventlog::emit(
            "body.gaze.v1",
            "siro-os.vrm",
            serde_json::json!({
                "x": dx,
                "y": dy,
                "yaw": self.look_target_yaw,
                "pitch": self.look_target_pitch,
            }),
        );
    }

    #[allow(clippy::too_many_arguments)]
    pub fn render_to_texture(
        &mut self,
        render_state: &egui_wgpu::RenderState,
        width: u32,
        height: u32,
        time_sec: f32,
        pose: &str,
        is_speaking: bool,
        is_busy: bool,
        mouth_level: f32,
        top_inset: f32,
        bottom_inset: f32,
    ) -> egui::TextureId {
        let w = width.clamp(320, 2560);
        let h = height.clamp(240, 1440);
        self.ensure_targets(render_state, w, h);

        let dt = (time_sec - self.last_frame_time).clamp(0.0, 0.1);
        self.last_frame_time = time_sec;

        // Smoothly track cursor; return naturally to center after 4s of stillness (or while sleeping)
        let (goal_yaw, goal_pitch) = if pose == "sleep" || (time_sec - self.look_last_active) > 4.0
        {
            (0.0_f32, 0.0_f32)
        } else {
            (self.look_target_yaw, self.look_target_pitch)
        };
        let smooth = (dt * 7.0).min(1.0);
        self.look_current_yaw += (goal_yaw - self.look_current_yaw) * smooth;
        self.look_current_pitch += (goal_pitch - self.look_current_pitch) * smooth;

        // 1. Sample VRMA motion pack + facial expressions (blink, lip-sync, gesture faces)
        let sampled = self
            .motions
            .update(time_sec, pose, is_speaking, mouth_level);

        // 2. Apply sparse facial morph targets onto Face primitives (< 0.15ms/frame)
        for prim in &mut self.primitives {
            if let Some(morph) = &mut prim.morph {
                morph.work_vertices.copy_from_slice(&morph.base_vertices);
                for (expr_name, &weight) in &sampled.expressions {
                    if weight <= 0.005 {
                        continue;
                    }
                    if let Some(deltas) = morph.deltas_by_expr.get(expr_name) {
                        for &(vi, d) in deltas {
                            let v = &mut morph.work_vertices[vi];
                            v.position[0] += d[0] * weight;
                            v.position[1] += d[1] * weight;
                            v.position[2] += d[2] * weight;
                        }
                    }
                }
                render_state.queue.write_buffer(
                    &prim.vertex_buf,
                    0,
                    bytemuck::cast_slice(&morph.work_vertices),
                );
            }
        }

        // 3. Update GPU skeletal skinning matrices (VRMA retargeted + cursor look-at)
        let joint_mats = self.compute_joint_matrices(
            time_sec,
            pose,
            is_speaking,
            is_busy,
            &sampled.rotations,
            sampled.hips_translation,
        );
        render_state
            .queue
            .write_buffer(&self.joints_buf, 0, bytemuck::cast_slice(&joint_mats));

        // 4. Fixed full-body camera (24 deg FOV, feet to raised-hand crown always in frame)
        let aspect = w as f32 / h as f32;
        let fov_rad = 24.0_f32.to_radians();
        let half_tan = (fov_rad * 0.5).tan();
        let (visible_height, center_y) = stage_frame(aspect, top_inset, bottom_inset);
        let dist = (visible_height * 0.5) / half_tan + 0.18;
        let cam_pos = Vec3::new(0.0, center_y, dist);
        let target = Vec3::new(0.0, center_y, 0.0);
        let view = Mat4::look_at_rh(cam_pos, target, Vec3::Y);
        let proj = Mat4::perspective_rh(fov_rad, aspect, 0.05, 30.0);

        // Ultra-subtle neutral rim only; light direction matches renderers/vrm (1.0, 1.6, 2.2)
        let rim_color = [0.85, 0.90, 0.98, 0.03];

        let cam_uniform = CameraUniform {
            view_proj: (proj * view).to_cols_array_2d(),
            camera_pos: [cam_pos.x, cam_pos.y, cam_pos.z, 1.0],
            light_dir: [0.34, 0.55, 0.76, 0.0],
            rim_color,
        };
        render_state
            .queue
            .write_buffer(&self.camera_buf, 0, bytemuck::bytes_of(&cam_uniform));

        // 5. 4x MSAA Render pass resolved cleanly into `color_view`
        let mut encoder = render_state
            .device
            .create_command_encoder(&wgpu::CommandEncoderDescriptor {
                label: Some("vrm_encoder"),
            });
        {
            let mut rpass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("vrm_pass"),
                color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                    view: self.msaa_view.as_ref().unwrap(),
                    resolve_target: Some(self.color_view.as_ref().unwrap()),
                    ops: wgpu::Operations {
                        // Deep clean slate matching ui.rs CentralPanel (no bright blue wash)
                        load: wgpu::LoadOp::Clear(wgpu::Color {
                            r: 0.004,
                            g: 0.006,
                            b: 0.012,
                            a: 1.0,
                        }),
                        store: wgpu::StoreOp::Discard,
                    },
                })],
                depth_stencil_attachment: Some(wgpu::RenderPassDepthStencilAttachment {
                    view: self.depth_view.as_ref().unwrap(),
                    depth_ops: Some(wgpu::Operations {
                        load: wgpu::LoadOp::Clear(1.0),
                        store: wgpu::StoreOp::Store,
                    }),
                    stencil_ops: None,
                }),
                occlusion_query_set: None,
                timestamp_writes: None,
            });

            rpass.set_bind_group(0, &self.scene_bind_group, &[]);
            // 1) Inverted-hull MToon outline pass (clean anime jawline/neck/body contour)
            rpass.set_pipeline(&self.outline_pipeline);
            for prim in &self.primitives {
                if !prim.has_outline {
                    continue;
                }
                rpass.set_bind_group(1, &prim.material_bind_group, &[]);
                rpass.set_vertex_buffer(0, prim.vertex_buf.slice(..));
                rpass.set_index_buffer(prim.index_buf.slice(..), wgpu::IndexFormat::Uint32);
                rpass.draw_indexed(0..prim.index_count, 0, 0..1);
            }

            // 2) Main MToon shaded passes (opaque/mask first, blend second)
            for prim in &self.primitives {
                let pipeline = match (prim.is_blend, prim.is_mask, prim.double_sided) {
                    (true, _, false) => &self.blend_cull_pipeline,
                    (true, _, true) => &self.blend_nocull_pipeline,
                    (false, true, false) => &self.mask_cull_pipeline,
                    (false, true, true) => &self.mask_nocull_pipeline,
                    (false, false, false) => &self.opaque_cull_pipeline,
                    (false, false, true) => &self.opaque_nocull_pipeline,
                };
                rpass.set_pipeline(pipeline);
                rpass.set_bind_group(1, &prim.material_bind_group, &[]);
                rpass.set_vertex_buffer(0, prim.vertex_buf.slice(..));
                rpass.set_index_buffer(prim.index_buf.slice(..), wgpu::IndexFormat::Uint32);
                rpass.draw_indexed(0..prim.index_count, 0, 0..1);
            }
        }
        render_state.queue.submit(Some(encoder.finish()));

        self.egui_tex_id.unwrap()
    }

    fn ensure_targets(&mut self, render_state: &egui_wgpu::RenderState, w: u32, h: u32) {
        if self.tex_size == (w, h) && self.egui_tex_id.is_some() {
            return;
        }
        let msaa_tex = render_state.device.create_texture(&wgpu::TextureDescriptor {
            label: Some("vrm_msaa_color"),
            size: wgpu::Extent3d {
                width: w,
                height: h,
                depth_or_array_layers: 1,
            },
            mip_level_count: 1,
            sample_count: MSAA_SAMPLES,
            dimension: wgpu::TextureDimension::D2,
            format: wgpu::TextureFormat::Rgba8UnormSrgb,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT,
            view_formats: &[],
        });
        let msaa_view = msaa_tex.create_view(&wgpu::TextureViewDescriptor::default());

        let color_tex = render_state.device.create_texture(&wgpu::TextureDescriptor {
            label: Some("vrm_color_target"),
            size: wgpu::Extent3d {
                width: w,
                height: h,
                depth_or_array_layers: 1,
            },
            mip_level_count: 1,
            sample_count: 1,
            dimension: wgpu::TextureDimension::D2,
            format: wgpu::TextureFormat::Rgba8UnormSrgb,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT | wgpu::TextureUsages::TEXTURE_BINDING,
            view_formats: &[],
        });
        let color_view = color_tex.create_view(&wgpu::TextureViewDescriptor::default());

        let depth_tex = render_state.device.create_texture(&wgpu::TextureDescriptor {
            label: Some("vrm_depth_target"),
            size: wgpu::Extent3d {
                width: w,
                height: h,
                depth_or_array_layers: 1,
            },
            mip_level_count: 1,
            sample_count: MSAA_SAMPLES,
            dimension: wgpu::TextureDimension::D2,
            format: wgpu::TextureFormat::Depth32Float,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT,
            view_formats: &[],
        });
        let depth_view = depth_tex.create_view(&wgpu::TextureViewDescriptor::default());

        let mut egui_renderer = render_state.renderer.write();
        if let Some(old_id) = self.egui_tex_id {
            egui_renderer.update_egui_texture_from_wgpu_texture(
                &render_state.device,
                &color_view,
                wgpu::FilterMode::Linear,
                old_id,
            );
        } else {
            let id = egui_renderer.register_native_texture(
                &render_state.device,
                &color_view,
                wgpu::FilterMode::Linear,
            );
            self.egui_tex_id = Some(id);
        }

        self.msaa_tex = Some(msaa_tex);
        self.msaa_view = Some(msaa_view);
        self.color_tex = Some(color_tex);
        self.color_view = Some(color_view);
        self.depth_view = Some(depth_view);
        self.tex_size = (w, h);
    }

    fn compute_joint_matrices(
        &self,
        t: f32,
        pose: &str,
        is_speaking: bool,
        is_busy: bool,
        vrma_rots: &HashMap<String, Quat>,
        vrma_hips_trans: Option<Vec3>,
    ) -> Vec<[[f32; 4]; 4]> {
        let mut local_rots: Vec<Quat> = self.nodes.iter().map(|n| n.rotation).collect();
        let mut local_trans: Vec<Vec3> = self.nodes.iter().map(|n| n.translation).collect();

        let breath = (t * 0.22 * std::f32::consts::TAU).sin();

        if !vrma_rots.is_empty() {
            // Exact VRM 1.0 VRMA normalized-to-raw bone retargeting:
            // raw_local_rot = parent_world_rest.inverse() * q_vrma * bone_world_rest
            for (bone_name, &q_vrma) in vrma_rots {
                if let Some(&idx) = self.human_bones.get(bone_name) {
                    let p_inv = self.nodes[idx].parent_world_rest_rot.inverse();
                    let w = self.nodes[idx].world_rest_rot;
                    local_rots[idx] = (p_inv * q_vrma * w).normalize();
                }
            }
            if let (Some(ht), Some(&hips_idx)) = (vrma_hips_trans, self.human_bones.get("hips")) {
                let p_inv = self.nodes[hips_idx].parent_world_rest_rot.inverse();
                local_trans[hips_idx] = p_inv * ht;
            }
            // Additive subtle breathing on chest so even loops feel alive
            if let Some(&chest_idx) = self.human_bones.get("chest") {
                let wr = self.nodes[chest_idx].world_rest_rot;
                let b_delta = wr.inverse() * Quat::from_rotation_x(breath * 0.012) * wr;
                local_rots[chest_idx] = (local_rots[chest_idx] * b_delta).normalize();
            }
        } else {
            // Fallback procedural pose when no .vrma clips are found
            let mut apply_world_rot = |bone_name: &str, world_delta: Quat| {
                if let Some(&idx) = self.human_bones.get(bone_name) {
                    let wr = self.nodes[idx].world_rest_rot;
                    let local_delta = wr.inverse() * world_delta * wr;
                    local_rots[idx] = (local_rots[idx] * local_delta).normalize();
                }
            };
            let sway = (t * 0.55).sin();
            let arm_drop = 1.20_f32 + breath * 0.015;
            apply_world_rot(
                "leftUpperArm",
                Quat::from_rotation_z(-arm_drop) * Quat::from_rotation_x(0.06),
            );
            apply_world_rot(
                "rightUpperArm",
                Quat::from_rotation_z(arm_drop) * Quat::from_rotation_x(0.06),
            );
            apply_world_rot("leftLowerArm", Quat::from_rotation_y(-0.14));
            apply_world_rot("rightLowerArm", Quat::from_rotation_y(0.14));
            apply_world_rot("chest", Quat::from_rotation_x(breath * 0.014));
            let (head_pitch, head_yaw) = if is_speaking {
                ((t * 3.2).sin() * 0.03, (t * 0.9).sin() * 0.04)
            } else if pose == "notebook" || pose == "think" || is_busy {
                (0.06, -0.04)
            } else if pose == "sleep" {
                (0.14, 0.0)
            } else {
                (0.0, sway * 0.035)
            };
            apply_world_rot(
                "head",
                Quat::from_rotation_y(head_yaw) * Quat::from_rotation_x(head_pitch),
            );
        }

        // Additive cursor look-at distributed across neck, head, and both eyes (zero Z-roll!)
        if self.look_current_yaw.abs() > 0.001 || self.look_current_pitch.abs() > 0.001 {
            let yaw = self.look_current_yaw;
            let pitch = self.look_current_pitch;
            let mut add_world_look = |bone_name: &str, y_w: f32, p_w: f32| {
                if let Some(&idx) = self.human_bones.get(bone_name) {
                    let wr = self.nodes[idx].world_rest_rot;
                    // +Y turns +Z toward +X (right); -X tilts +Z toward +Y (up)
                    let delta =
                        Quat::from_rotation_y(yaw * y_w) * Quat::from_rotation_x(-pitch * p_w);
                    let local_delta = wr.inverse() * delta * wr;
                    local_rots[idx] = (local_rots[idx] * local_delta).normalize();
                }
            };
            add_world_look("neck", 0.28, 0.25);
            add_world_look("head", 0.55, 0.50);
            add_world_look("leftEye", 0.42, 0.45);
            add_world_look("rightEye", 0.42, 0.45);
        }

        // Compute world matrices top-down
        let n = self.nodes.len();
        let mut world_mats = vec![Mat4::IDENTITY; n];
        let mut done = vec![false; n];
        for i in 0..n {
            compute_world_mat(
                i,
                &self.nodes,
                &local_trans,
                &local_rots,
                &mut world_mats,
                &mut done,
            );
        }

        let mut out = vec![Mat4::IDENTITY.to_cols_array_2d(); MAX_JOINTS];
        for (slot, (&joint_node, ibm)) in self
            .skin_joints
            .iter()
            .zip(self.inverse_bind_mats.iter())
            .enumerate()
            .take(MAX_JOINTS)
        {
            out[slot] = (world_mats[joint_node] * *ibm).to_cols_array_2d();
        }
        out
    }
}

type ExprBindingMap = HashMap<String, Vec<(usize, usize, f32)>>;

fn parse_vrm_metadata(path: &Path) -> (HashMap<String, usize>, ExprBindingMap, Vec<MToonMeta>) {
    let mut bones = HashMap::new();
    let mut exprs: ExprBindingMap = HashMap::new();
    let mut metas: Vec<MToonMeta> = Vec::new();
    let Ok(bytes) = std::fs::read(path) else {
        return (bones, exprs, metas);
    };
    if bytes.len() < 20 || &bytes[0..4] != b"glTF" {
        return (bones, exprs, metas);
    }
    let chunk_len = u32::from_le_bytes([bytes[12], bytes[13], bytes[14], bytes[15]]) as usize;
    if bytes.len() < 20 + chunk_len {
        return (bones, exprs, metas);
    }
    let Ok(root) = serde_json::from_slice::<serde_json::Value>(&bytes[20..20 + chunk_len]) else {
        return (bones, exprs, metas);
    };

    if let Some(mats) = root.get("materials").and_then(|v| v.as_array()) {
        for m in mats {
            let mut meta = MToonMeta::default();
            if let Some(ext) = m.pointer("/extensions/VRMC_materials_mtoon") {
                if let Some(a) = ext.get("shadeColorFactor").and_then(|v| v.as_array()) {
                    if a.len() >= 3 {
                        meta.shade_color = [
                            a[0].as_f64().unwrap_or(1.0) as f32,
                            a[1].as_f64().unwrap_or(1.0) as f32,
                            a[2].as_f64().unwrap_or(1.0) as f32,
                        ];
                    }
                }
                meta.shade_tex_index = ext
                    .pointer("/shadeMultiplyTexture/index")
                    .and_then(|v| v.as_u64())
                    .map(|n| n as usize);
                if let Some(s) = ext.get("shadingShiftFactor").and_then(|v| v.as_f64()) {
                    meta.shading_shift = s as f32;
                }
                if let Some(t) = ext.get("shadingToonyFactor").and_then(|v| v.as_f64()) {
                    meta.shading_toony = t as f32;
                }
                if let Some(g) = ext.get("giEqualizationFactor").and_then(|v| v.as_f64()) {
                    meta.gi_equalization = g as f32;
                }
                let outline_mode = ext
                    .get("outlineWidthMode")
                    .and_then(|v| v.as_str())
                    .unwrap_or("none");
                if outline_mode == "worldCoordinates" {
                    meta.outline_width = ext
                        .get("outlineWidthFactor")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(0.0) as f32;
                }
                if let Some(a) = ext.get("outlineColorFactor").and_then(|v| v.as_array()) {
                    if a.len() >= 3 {
                        meta.outline_color = [
                            a[0].as_f64().unwrap_or(0.06) as f32,
                            a[1].as_f64().unwrap_or(0.01) as f32,
                            a[2].as_f64().unwrap_or(0.015) as f32,
                        ];
                    }
                }
                if let Some(mix) = ext.get("outlineLightingMixFactor").and_then(|v| v.as_f64()) {
                    meta.outline_lighting_mix = mix as f32;
                }
            }
            metas.push(meta);
        }
    }

    if let Some(hb) = root
        .pointer("/extensions/VRMC_vrm/humanoid/humanBones")
        .and_then(|v| v.as_object())
    {
        for (name, obj) in hb {
            if let Some(idx) = obj.get("node").and_then(|n| n.as_u64()) {
                bones.insert(name.clone(), idx as usize);
            }
        }
    } else if let Some(hb) = root
        .pointer("/extensions/VRM/humanoid/humanBones")
        .and_then(|v| v.as_array())
    {
        for item in hb {
            if let (Some(name), Some(idx)) = (
                item.get("bone").and_then(|s| s.as_str()),
                item.get("node").and_then(|n| n.as_u64()),
            ) {
                bones.insert(name.to_string(), idx as usize);
            }
        }
    }

    if let Some(preset) = root
        .pointer("/extensions/VRMC_vrm/expressions/preset")
        .and_then(|v| v.as_object())
    {
        for (expr_name, cfg) in preset {
            if let Some(binds) = cfg.get("morphTargetBinds").and_then(|v| v.as_array()) {
                let mut list = Vec::new();
                for b in binds {
                    if let (Some(node), Some(index)) = (
                        b.get("node").and_then(|v| v.as_u64()),
                        b.get("index").and_then(|v| v.as_u64()),
                    ) {
                        let weight = b.get("weight").and_then(|v| v.as_f64()).unwrap_or(1.0) as f32;
                        list.push((node as usize, index as usize, weight));
                    }
                }
                if !list.is_empty() {
                    exprs.insert(expr_name.clone(), list);
                }
            }
        }
    }

    (bones, exprs, metas)
}

fn compute_rest_rot(
    idx: usize,
    nodes: &[NodeRest],
    out: &mut [Quat],
    done: &mut [bool],
) -> Quat {
    if done[idx] {
        return out[idx];
    }
    let parent_rot = match nodes[idx].parent {
        Some(p) => compute_rest_rot(p, nodes, out, done),
        None => Quat::IDENTITY,
    };
    let r = (parent_rot * nodes[idx].rotation).normalize();
    out[idx] = r;
    done[idx] = true;
    r
}

fn compute_world_mat(
    idx: usize,
    nodes: &[NodeRest],
    trans: &[Vec3],
    rots: &[Quat],
    out: &mut [Mat4],
    done: &mut [bool],
) -> Mat4 {
    if done[idx] {
        return out[idx];
    }
    let parent_m = match nodes[idx].parent {
        Some(p) => compute_world_mat(p, nodes, trans, rots, out, done),
        None => Mat4::IDENTITY,
    };
    let local_m = Mat4::from_scale_rotation_translation(nodes[idx].scale, rots[idx], trans[idx]);
    let w = parent_m * local_m;
    out[idx] = w;
    done[idx] = true;
    w
}

fn image_data_to_capped_rgba8(img: &gltf::image::Data, max_dim: u32) -> (u32, u32, Vec<u8>) {
    let raw = image_data_to_rgba8(img);
    if img.width <= max_dim && img.height <= max_dim {
        return (img.width, img.height, raw);
    }
    let scale = (max_dim as f32 / img.width.max(img.height) as f32).min(1.0);
    let nw = ((img.width as f32 * scale).round() as u32).max(1);
    let nh = ((img.height as f32 * scale).round() as u32).max(1);
    if let Some(buf) = image::RgbaImage::from_raw(img.width, img.height, raw.clone()) {
        let resized =
            image::imageops::resize(&buf, nw, nh, image::imageops::FilterType::Triangle);
        return (nw, nh, resized.into_raw());
    }
    (img.width, img.height, raw)
}

fn image_data_to_rgba8(img: &gltf::image::Data) -> Vec<u8> {
    match img.format {
        gltf::image::Format::R8G8B8A8 => img.pixels.clone(),
        gltf::image::Format::R8G8B8 => {
            let mut out = Vec::with_capacity((img.width * img.height * 4) as usize);
            for chunk in img.pixels.chunks_exact(3) {
                out.extend_from_slice(&[chunk[0], chunk[1], chunk[2], 255]);
            }
            out
        }
        gltf::image::Format::R8 => {
            let mut out = Vec::with_capacity((img.width * img.height * 4) as usize);
            for &v in &img.pixels {
                out.extend_from_slice(&[v, v, v, 255]);
            }
            out
        }
        gltf::image::Format::R8G8 => {
            let mut out = Vec::with_capacity((img.width * img.height * 4) as usize);
            for chunk in img.pixels.chunks_exact(2) {
                out.extend_from_slice(&[chunk[0], chunk[0], chunk[0], chunk[1]]);
            }
            out
        }
        _ => vec![255; (img.width * img.height * 4) as usize],
    }
}

fn upload_rgba_texture(
    device: &wgpu::Device,
    queue: &wgpu::Queue,
    width: u32,
    height: u32,
    rgba: &[u8],
) -> wgpu::TextureView {
    let tex = device.create_texture(&wgpu::TextureDescriptor {
        label: Some("vrm_tex"),
        size: wgpu::Extent3d {
            width: width.max(1),
            height: height.max(1),
            depth_or_array_layers: 1,
        },
        mip_level_count: 1,
        sample_count: 1,
        dimension: wgpu::TextureDimension::D2,
        format: wgpu::TextureFormat::Rgba8UnormSrgb,
        usage: wgpu::TextureUsages::TEXTURE_BINDING | wgpu::TextureUsages::COPY_DST,
        view_formats: &[],
    });
    queue.write_texture(
        wgpu::TexelCopyTextureInfo {
            texture: &tex,
            mip_level: 0,
            origin: wgpu::Origin3d::ZERO,
            aspect: wgpu::TextureAspect::All,
        },
        rgba,
        wgpu::TexelCopyBufferLayout {
            offset: 0,
            bytes_per_row: Some(4 * width.max(1)),
            rows_per_image: Some(height.max(1)),
        },
        wgpu::Extent3d {
            width: width.max(1),
            height: height.max(1),
            depth_or_array_layers: 1,
        },
    );
    tex.create_view(&wgpu::TextureViewDescriptor::default())
}

fn build_pipeline(
    device: &wgpu::Device,
    layout: &wgpu::PipelineLayout,
    shader: &wgpu::ShaderModule,
    target_format: wgpu::TextureFormat,
    blend: bool,
    alpha_to_coverage: bool,
    cull_back: bool,
) -> wgpu::RenderPipeline {
    let blend_state = if blend {
        // Keep destination alpha pinned at 1.0 (OVER for alpha) so semi-transparent VRM quads
        // never punch translucent halo artifacts into egui's background composite.
        wgpu::BlendState {
            color: wgpu::BlendComponent {
                src_factor: wgpu::BlendFactor::SrcAlpha,
                dst_factor: wgpu::BlendFactor::OneMinusSrcAlpha,
                operation: wgpu::BlendOperation::Add,
            },
            alpha: wgpu::BlendComponent {
                src_factor: wgpu::BlendFactor::One,
                dst_factor: wgpu::BlendFactor::OneMinusSrcAlpha,
                operation: wgpu::BlendOperation::Add,
            },
        }
    } else {
        wgpu::BlendState::REPLACE
    };
    device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
        label: Some("vrm_pipeline"),
        layout: Some(layout),
        vertex: wgpu::VertexState {
            module: shader,
            entry_point: Some("vs_main"),
            buffers: &[wgpu::VertexBufferLayout {
                array_stride: std::mem::size_of::<VrmVertex>() as u64,
                step_mode: wgpu::VertexStepMode::Vertex,
                attributes: &[
                    wgpu::VertexAttribute {
                        offset: 0,
                        shader_location: 0,
                        format: wgpu::VertexFormat::Float32x3,
                    },
                    wgpu::VertexAttribute {
                        offset: 12,
                        shader_location: 1,
                        format: wgpu::VertexFormat::Float32x3,
                    },
                    wgpu::VertexAttribute {
                        offset: 24,
                        shader_location: 2,
                        format: wgpu::VertexFormat::Float32x2,
                    },
                    wgpu::VertexAttribute {
                        offset: 32,
                        shader_location: 3,
                        format: wgpu::VertexFormat::Uint32x4,
                    },
                    wgpu::VertexAttribute {
                        offset: 48,
                        shader_location: 4,
                        format: wgpu::VertexFormat::Float32x4,
                    },
                ],
            }],
            compilation_options: Default::default(),
        },
        fragment: Some(wgpu::FragmentState {
            module: shader,
            entry_point: Some("fs_main"),
            targets: &[Some(wgpu::ColorTargetState {
                format: target_format,
                blend: Some(blend_state),
                write_mask: wgpu::ColorWrites::ALL,
            })],
            compilation_options: Default::default(),
        }),
        primitive: wgpu::PrimitiveState {
            topology: wgpu::PrimitiveTopology::TriangleList,
            cull_mode: if cull_back {
                Some(wgpu::Face::Back)
            } else {
                None
            },
            ..Default::default()
        },
        depth_stencil: Some(wgpu::DepthStencilState {
            format: wgpu::TextureFormat::Depth32Float,
            depth_write_enabled: !blend,
            depth_compare: wgpu::CompareFunction::LessEqual,
            stencil: wgpu::StencilState::default(),
            bias: wgpu::DepthBiasState::default(),
        }),
        multisample: wgpu::MultisampleState {
            count: MSAA_SAMPLES,
            mask: !0,
            alpha_to_coverage_enabled: alpha_to_coverage,
        },
        multiview: None,
        cache: None,
    })
}

fn build_outline_pipeline(
    device: &wgpu::Device,
    layout: &wgpu::PipelineLayout,
    shader: &wgpu::ShaderModule,
    target_format: wgpu::TextureFormat,
) -> wgpu::RenderPipeline {
    device.create_render_pipeline(&wgpu::RenderPipelineDescriptor {
        label: Some("vrm_outline_pipeline"),
        layout: Some(layout),
        vertex: wgpu::VertexState {
            module: shader,
            entry_point: Some("vs_outline"),
            buffers: &[wgpu::VertexBufferLayout {
                array_stride: std::mem::size_of::<VrmVertex>() as u64,
                step_mode: wgpu::VertexStepMode::Vertex,
                attributes: &[
                    wgpu::VertexAttribute {
                        offset: 0,
                        shader_location: 0,
                        format: wgpu::VertexFormat::Float32x3,
                    },
                    wgpu::VertexAttribute {
                        offset: 12,
                        shader_location: 1,
                        format: wgpu::VertexFormat::Float32x3,
                    },
                    wgpu::VertexAttribute {
                        offset: 24,
                        shader_location: 2,
                        format: wgpu::VertexFormat::Float32x2,
                    },
                    wgpu::VertexAttribute {
                        offset: 32,
                        shader_location: 3,
                        format: wgpu::VertexFormat::Uint32x4,
                    },
                    wgpu::VertexAttribute {
                        offset: 48,
                        shader_location: 4,
                        format: wgpu::VertexFormat::Float32x4,
                    },
                ],
            }],
            compilation_options: Default::default(),
        },
        fragment: Some(wgpu::FragmentState {
            module: shader,
            entry_point: Some("fs_outline"),
            targets: &[Some(wgpu::ColorTargetState {
                format: target_format,
                blend: Some(wgpu::BlendState::REPLACE),
                write_mask: wgpu::ColorWrites::ALL,
            })],
            compilation_options: Default::default(),
        }),
        primitive: wgpu::PrimitiveState {
            topology: wgpu::PrimitiveTopology::TriangleList,
            cull_mode: Some(wgpu::Face::Front),
            ..Default::default()
        },
        depth_stencil: Some(wgpu::DepthStencilState {
            format: wgpu::TextureFormat::Depth32Float,
            depth_write_enabled: true,
            depth_compare: wgpu::CompareFunction::LessEqual,
            stencil: wgpu::StencilState::default(),
            bias: wgpu::DepthBiasState::default(),
        }),
        multisample: wgpu::MultisampleState {
            count: MSAA_SAMPLES,
            mask: !0,
            alpha_to_coverage_enabled: false,
        },
        multiview: None,
        cache: None,
    })
}
