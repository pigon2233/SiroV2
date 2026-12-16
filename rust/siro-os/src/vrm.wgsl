struct CameraUniform {
    view_proj: mat4x4<f32>,
    camera_pos: vec4<f32>,
    light_dir: vec4<f32>,
    rim_color: vec4<f32>,
};

struct MaterialUniform {
    base_color: vec4<f32>,
    alpha_cutoff: f32,
    is_mask: f32,
    _pad0: f32,
    _pad1: f32,
};

@group(0) @binding(0) var<uniform> cam: CameraUniform;
@group(0) @binding(1) var<storage, read> joints: array<mat4x4<f32>>;

@group(1) @binding(0) var<uniform> mat: MaterialUniform;
@group(1) @binding(1) var base_tex: texture_2d<f32>;
@group(1) @binding(2) var base_sampler: sampler;

struct VertexIn {
    @location(0) position: vec3<f32>,
    @location(1) normal: vec3<f32>,
    @location(2) uv: vec2<f32>,
    @location(3) joints: vec4<u32>,
    @location(4) weights: vec4<f32>,
};

struct VertexOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) world_pos: vec3<f32>,
    @location(1) world_normal: vec3<f32>,
    @location(2) uv: vec2<f32>,
};

@vertex
fn vs_main(in: VertexIn) -> VertexOut {
    let w_sum = in.weights.x + in.weights.y + in.weights.z + in.weights.w;
    var skin_mat = mat4x4<f32>(
        vec4<f32>(1.0, 0.0, 0.0, 0.0),
        vec4<f32>(0.0, 1.0, 0.0, 0.0),
        vec4<f32>(0.0, 0.0, 1.0, 0.0),
        vec4<f32>(0.0, 0.0, 0.0, 1.0),
    );
    if (w_sum > 0.0001) {
        let nw = in.weights / w_sum;
        skin_mat =
            joints[in.joints.x] * nw.x +
            joints[in.joints.y] * nw.y +
            joints[in.joints.z] * nw.z +
            joints[in.joints.w] * nw.w;
    }

    let world_p = skin_mat * vec4<f32>(in.position, 1.0);
    let world_n = normalize((skin_mat * vec4<f32>(in.normal, 0.0)).xyz);

    var out: VertexOut;
    out.clip_pos = cam.view_proj * world_p;
    out.world_pos = world_p.xyz;
    out.world_normal = world_n;
    out.uv = in.uv;
    return out;
}

@fragment
fn fs_main(in: VertexOut) -> @location(0) vec4<f32> {
    let tex = textureSample(base_tex, base_sampler, in.uv);
    let albedo = tex * mat.base_color;

    if (mat.is_mask > 0.5 && albedo.a < mat.alpha_cutoff) {
        discard;
    }

    let n = normalize(in.world_normal);
    let l = normalize(cam.light_dir.xyz);
    let v = normalize(cam.camera_pos.xyz - in.world_pos);

    // Soft anime MToon-inspired half-Lambert shading (bright, clean skin & hair tones)
    let ndotl = dot(n, l);
    let half_lambert = clamp(ndotl * 0.5 + 0.5, 0.0, 1.0);
    let toon = smoothstep(0.32, 0.62, half_lambert);
    let shadow_tint = vec3<f32>(0.80, 0.83, 0.92);
    let lit_color = albedo.rgb * mix(shadow_tint, vec3<f32>(1.04, 1.03, 1.02), toon);

    // Subtle SIRO OS rim light on silhouette edges
    let fresnel = pow(1.0 - max(dot(n, v), 0.0), 3.2);
    let rim = cam.rim_color.rgb * fresnel * cam.rim_color.a;

    return vec4<f32>(lit_color + rim, albedo.a);
}
