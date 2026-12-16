use bytemuck::{Pod, Zeroable};
use eframe::egui_wgpu;
use eframe::wgpu;
use glam::{Mat4, Quat, Vec3};
use std::collections::HashMap;
use std::path::Path;

const MAX_JOINTS: usize = 256;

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
    alpha_cutoff: f32,
    is_mask: f32,
    _pad0: f32,
    _pad1: f32,
}

struct NodeRest {
    parent: Option<usize>,
    translation: Vec3,
    rotation: Quat,
    scale: Vec3,
    world_rest_rot: Quat,
}

struct GpuPrimitive {
    vertex_buf: wgpu::Buffer,
    index_buf: wgpu::Buffer,
    index_count: u32,
    material_bind_group: wgpu::BindGroup,
    is_blend: bool,
    double_sided: bool,
}

pub struct VrmRenderer {
    opaque_cull_pipeline: wgpu::RenderPipeline,
    opaque_nocull_pipeline: wgpu::RenderPipeline,
    blend_cull_pipeline: wgpu::RenderPipeline,
    blend_nocull_pipeline: wgpu::RenderPipeline,
    scene_bind_group: wgpu::BindGroup,
    camera_buf: wgpu::Buffer,
    joints_buf: wgpu::Buffer,
    primitives: Vec<GpuPrimitive>,
    nodes: Vec<NodeRest>,
    skin_joints: Vec<usize>,
    inverse_bind_mats: Vec<Mat4>,
    human_bones: HashMap<String, usize>,
    color_tex: Option<wgpu::Texture>,
    color_view: Option<wgpu::TextureView>,
    depth_view: Option<wgpu::TextureView>,
    egui_tex_id: Option<egui::TextureId>,
    tex_size: (u32, u32),
    pub camera_yaw: f32,
    pub camera_zoom: f32,
    pub camera_y_offset: f32,
}

impl VrmRenderer {
    pub fn load(
        path: &Path,
        device: &wgpu::Device,
        queue: &wgpu::Queue,
    ) -> Result<Self, String> {
        let (doc, buffers, images) = gltf::import(path)
            .map_err(|e| format!("failed to import VRM {}: {e}", path.display()))?;

        // Parse humanoid bone map directly from the GLB JSON chunk (VRM 1.0 VRMC_vrm or VRM 0.x VRM)
        let human_bones = parse_vrm_humanoid_bones(path);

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
                }
            })
            .collect();

        // Compute world rest rotations so world-space pose deltas work cleanly on any rig
        let mut rest_world_rot = vec![Quat::IDENTITY; node_count];
        let mut computed = vec![false; node_count];
        for i in 0..node_count {
            compute_rest_rot(i, &nodes, &mut rest_world_rot, &mut computed);
        }
        for (i, node) in nodes.iter_mut().enumerate() {
            node.world_rest_rot = rest_world_rot[i];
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

        // Layouts & shader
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
                    visibility: wgpu::ShaderStages::FRAGMENT,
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
            ],
        });

        let pipeline_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("vrm_pipeline_layout"),
            bind_group_layouts: &[&scene_bgl, &mat_bgl],
            push_constant_ranges: &[],
        });

        let target_format = wgpu::TextureFormat::Rgba8UnormSrgb;
        let opaque_cull_pipeline =
            build_pipeline(device, &pipeline_layout, &shader, target_format, false, true);
        let opaque_nocull_pipeline =
            build_pipeline(device, &pipeline_layout, &shader, target_format, false, false);
        let blend_cull_pipeline =
            build_pipeline(device, &pipeline_layout, &shader, target_format, true, true);
        let blend_nocull_pipeline =
            build_pipeline(device, &pipeline_layout, &shader, target_format, true, false);

        // Camera & joints buffers
        let init_cam = CameraUniform {
            view_proj: Mat4::IDENTITY.to_cols_array_2d(),
            camera_pos: [0.0, 1.38, 1.55, 1.0],
            light_dir: [0.35, 0.55, 0.85, 0.0],
            rim_color: [0.22, 0.74, 0.97, 0.28],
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

        // Upload images to GPU textures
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
            let rgba = image_data_to_rgba8(img);
            gpu_image_views.push(upload_rgba_texture(device, queue, img.width, img.height, &rgba));
        }

        // Create material bind groups
        let mut mat_entries: Vec<(wgpu::BindGroup, bool, bool)> = Vec::new();
        for material in doc.materials() {
            let pbr = material.pbr_metallic_roughness();
            let base_color = pbr.base_color_factor();
            let alpha_mode = material.alpha_mode();
            let is_mask = matches!(alpha_mode, gltf::material::AlphaMode::Mask);
            let is_blend = matches!(alpha_mode, gltf::material::AlphaMode::Blend);
            let alpha_cutoff = material.alpha_cutoff().unwrap_or(0.5);
            let double_sided = material.double_sided();

            let tex_view = pbr
                .base_color_texture()
                .and_then(|info| gpu_image_views.get(info.texture().source().index()))
                .unwrap_or(&fallback_view);

            let mat_uniform = MaterialUniform {
                base_color,
                alpha_cutoff,
                is_mask: if is_mask { 1.0 } else { 0.0 },
                _pad0: 0.0,
                _pad1: 0.0,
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
                        resource: wgpu::BindingResource::TextureView(tex_view),
                    },
                    wgpu::BindGroupEntry {
                        binding: 2,
                        resource: wgpu::BindingResource::Sampler(&sampler),
                    },
                ],
            });
            mat_entries.push((bg, is_blend, double_sided));
        }

        // Build vertex/index buffers for all meshes
        let mut primitives = Vec::new();
        for mesh in doc.meshes() {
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
                if let Some((bg, is_blend, double_sided)) = mat_entries.get(mat_idx) {
                    primitives.push(GpuPrimitive {
                        vertex_buf,
                        index_buf,
                        index_count: indices.len() as u32,
                        material_bind_group: bg.clone(),
                        is_blend: *is_blend,
                        double_sided: *double_sided,
                    });
                }
            }
        }

        // Draw opaque & mask first, blend (eyes/lashes/brows) second
        primitives.sort_by_key(|p| p.is_blend);

        Ok(Self {
            opaque_cull_pipeline,
            opaque_nocull_pipeline,
            blend_cull_pipeline,
            blend_nocull_pipeline,
            scene_bind_group,
            camera_buf,
            joints_buf,
            primitives,
            nodes,
            skin_joints,
            inverse_bind_mats,
            human_bones,
            color_tex: None,
            color_view: None,
            depth_view: None,
            egui_tex_id: None,
            tex_size: (0, 0),
            camera_yaw: 0.0,
            camera_zoom: 1.55,
            camera_y_offset: 1.32,
        })
    }

    pub fn render_to_texture(
        &mut self,
        render_state: &egui_wgpu::RenderState,
        width: u32,
        height: u32,
        time_sec: f32,
        pose: &str,
        is_speaking: bool,
        is_busy: bool,
    ) -> egui::TextureId {
        let w = width.clamp(320, 2560);
        let h = height.clamp(240, 1440);
        self.ensure_targets(render_state, w, h);

        // Update skeletal animation
        let joint_mats = self.compute_joint_matrices(time_sec, pose, is_speaking, is_busy);
        render_state
            .queue
            .write_buffer(&self.joints_buf, 0, bytemuck::cast_slice(&joint_mats));

        // Update camera
        let aspect = w as f32 / h as f32;
        let dist = self.camera_zoom.clamp(0.75, 2.8);
        let cam_pos = Vec3::new(
            self.camera_yaw.sin() * dist,
            self.camera_y_offset + 0.03,
            self.camera_yaw.cos() * dist,
        );
        let target = Vec3::new(0.0, self.camera_y_offset, 0.0);
        let view = Mat4::look_at_rh(cam_pos, target, Vec3::Y);
        let proj = Mat4::perspective_rh(34.0_f32.to_radians(), aspect, 0.05, 20.0);

        let rim_color = if is_speaking {
            [0.10, 0.85, 0.65, 0.42]
        } else if is_busy {
            [0.95, 0.65, 0.15, 0.35]
        } else {
            [0.22, 0.74, 0.97, 0.28]
        };

        let cam_uniform = CameraUniform {
            view_proj: (proj * view).to_cols_array_2d(),
            camera_pos: [cam_pos.x, cam_pos.y, cam_pos.z, 1.0],
            light_dir: [0.35, 0.55, 0.85, 0.0],
            rim_color,
        };
        render_state
            .queue
            .write_buffer(&self.camera_buf, 0, bytemuck::bytes_of(&cam_uniform));

        let mut encoder = render_state
            .device
            .create_command_encoder(&wgpu::CommandEncoderDescriptor {
                label: Some("vrm_encoder"),
            });
        {
            let mut rpass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("vrm_pass"),
                color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                    view: self.color_view.as_ref().unwrap(),
                    resolve_target: None,
                    ops: wgpu::Operations {
                        load: wgpu::LoadOp::Clear(wgpu::Color {
                            r: 0.024,
                            g: 0.040,
                            b: 0.072,
                            a: 1.0,
                        }),
                        store: wgpu::StoreOp::Store,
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
            for prim in &self.primitives {
                let pipeline = match (prim.is_blend, prim.double_sided) {
                    (false, false) => &self.opaque_cull_pipeline,
                    (false, true) => &self.opaque_nocull_pipeline,
                    (true, false) => &self.blend_cull_pipeline,
                    (true, true) => &self.blend_nocull_pipeline,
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
            sample_count: 1,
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
    ) -> Vec<[[f32; 4]; 4]> {
        let mut local_rots: Vec<Quat> = self.nodes.iter().map(|n| n.rotation).collect();
        let mut local_trans: Vec<Vec3> = self.nodes.iter().map(|n| n.translation).collect();

        // Helper: apply an intuitive world-space delta rotation onto a humanoid bone
        let mut apply_world_rot = |bone_name: &str, world_delta: Quat| {
            if let Some(&idx) = self.human_bones.get(bone_name) {
                let wr = self.nodes[idx].world_rest_rot;
                let local_delta = wr.inverse() * world_delta * wr;
                local_rots[idx] = (local_rots[idx] * local_delta).normalize();
            }
        };

        let breath = (t * 1.55).sin();
        let sway = (t * 0.55).sin();

        // 1. Natural relaxed standing arms (eliminates stiff T-pose!)
        let arm_drop = 1.20_f32 + breath * 0.015; // ~69 deg down
        let left_arm_z = -arm_drop;
        let right_arm_z = arm_drop;
        apply_world_rot(
            "leftUpperArm",
            Quat::from_rotation_z(left_arm_z) * Quat::from_rotation_x(0.06),
        );
        apply_world_rot(
            "rightUpperArm",
            Quat::from_rotation_z(right_arm_z) * Quat::from_rotation_x(0.06),
        );
        apply_world_rot("leftLowerArm", Quat::from_rotation_y(-0.14));
        apply_world_rot("rightLowerArm", Quat::from_rotation_y(0.14));

        // 2. Subtle natural breathing & torso sway
        apply_world_rot(
            "spine",
            Quat::from_rotation_x(breath * 0.012) * Quat::from_rotation_y(sway * 0.018),
        );
        apply_world_rot("chest", Quat::from_rotation_x(breath * 0.016));
        if let Some(&hips_idx) = self.human_bones.get("hips") {
            local_trans[hips_idx].y += breath * 0.004;
        }

        // 3. Head stays UPRIGHT (zero crooked Z roll!) — only reflects real state
        let (head_pitch, head_yaw) = if is_speaking {
            ((t * 3.2).sin() * 0.035, (t * 0.9).sin() * 0.05)
        } else if pose == "notebook" || pose == "think" || is_busy {
            (0.06, -0.05 + (t * 0.4).sin() * 0.03)
        } else if pose == "sleep" {
            (0.14, 0.0)
        } else if pose == "stretch" {
            (-0.04, (t * 0.8).sin() * 0.09)
        } else {
            (0.0, sway * 0.035)
        };
        apply_world_rot(
            "head",
            Quat::from_rotation_y(head_yaw) * Quat::from_rotation_x(head_pitch),
        );

        // Compute world matrices top-down
        let n = self.nodes.len();
        let mut world_mats = vec![Mat4::IDENTITY; n];
        let mut done = vec![false; n];
        for i in 0..n {
            compute_world_mat(i, &self.nodes, &local_trans, &local_rots, &mut world_mats, &mut done);
        }

        // Skinning palette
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

fn parse_vrm_humanoid_bones(path: &Path) -> HashMap<String, usize> {
    let mut map = HashMap::new();
    let Ok(bytes) = std::fs::read(path) else {
        return map;
    };
    if bytes.len() < 20 || &bytes[0..4] != b"glTF" {
        return map;
    }
    let chunk_len = u32::from_le_bytes([bytes[12], bytes[13], bytes[14], bytes[15]]) as usize;
    if bytes.len() < 20 + chunk_len {
        return map;
    }
    let Ok(root) = serde_json::from_slice::<serde_json::Value>(&bytes[20..20 + chunk_len]) else {
        return map;
    };
    if let Some(hb) = root
        .pointer("/extensions/VRMC_vrm/humanoid/humanBones")
        .and_then(|v| v.as_object())
    {
        for (name, obj) in hb {
            if let Some(idx) = obj.get("node").and_then(|n| n.as_u64()) {
                map.insert(name.clone(), idx as usize);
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
                map.insert(name.to_string(), idx as usize);
            }
        }
    }
    map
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
    cull_back: bool,
) -> wgpu::RenderPipeline {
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
                blend: Some(if blend {
                    wgpu::BlendState::ALPHA_BLENDING
                } else {
                    wgpu::BlendState::REPLACE
                }),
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
        multisample: wgpu::MultisampleState::default(),
        multiview: None,
        cache: None,
    })
}
