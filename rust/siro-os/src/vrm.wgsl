struct CameraUniform {
    view_proj: mat4x4<f32>,
    camera_pos: vec4<f32>,
    light_dir: vec4<f32>,
    rim_color: vec4<f32>,
};

struct MaterialUniform {
    base_color: vec4<f32>,
    shade_color: vec4<f32>,
    outline_color: vec4<f32>, // rgb = linear outline color, a = outline_lighting_mix
    params0: vec4<f32>,       // [alpha_cutoff, is_mask, is_blend, outline_width]
    params1: vec4<f32>,       // [shading_shift, shading_toony, gi_equalization, is_skin]
};

@group(0) @binding(0) var<uniform> cam: CameraUniform;
@group(0) @binding(1) var<storage, read> joints: array<mat4x4<f32>>;

@group(1) @binding(0) var<uniform> mat: MaterialUniform;
@group(1) @binding(1) var base_tex: texture_2d<f32>;
@group(1) @binding(2) var base_sampler: sampler;
@group(1) @binding(3) var shade_tex: texture_2d<f32>;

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

fn compute_skin_mat(in: VertexIn) -> mat4x4<f32> {
    let w_sum = in.weights.x + in.weights.y + in.weights.z + in.weights.w;
    if (w_sum > 0.0001) {
        let nw = in.weights / w_sum;
        return joints[in.joints.x] * nw.x +
            joints[in.joints.y] * nw.y +
            joints[in.joints.z] * nw.z +
            joints[in.joints.w] * nw.w;
    }
    return mat4x4<f32>(
        vec4<f32>(1.0, 0.0, 0.0, 0.0),
        vec4<f32>(0.0, 1.0, 0.0, 0.0),
        vec4<f32>(0.0, 0.0, 1.0, 0.0),
        vec4<f32>(0.0, 0.0, 0.0, 1.0),
    );
}

@vertex
fn vs_main(in: VertexIn) -> VertexOut {
    let skin_mat = compute_skin_mat(in);
    let world_p = skin_mat * vec4<f32>(in.position, 1.0);
    let world_n = normalize((skin_mat * vec4<f32>(in.normal, 0.0)).xyz);

    var out: VertexOut;
    out.clip_pos = cam.view_proj * world_p;
    out.world_pos = world_p.xyz;
    out.world_normal = world_n;
    out.uv = in.uv;
    return out;
}

@vertex
fn vs_outline(in: VertexIn) -> VertexOut {
    let skin_mat = compute_skin_mat(in);
    let world_n = normalize((skin_mat * vec4<f32>(in.normal, 0.0)).xyz);
    let outline_w = mat.params0.w;
    let world_p = (skin_mat * vec4<f32>(in.position, 1.0)).xyz + world_n * outline_w;

    var out: VertexOut;
    out.clip_pos = cam.view_proj * vec4<f32>(world_p, 1.0);
    out.world_pos = world_p;
    out.world_normal = world_n;
    out.uv = in.uv;
    return out;
}

@fragment
fn fs_main(in: VertexOut) -> @location(0) vec4<f32> {
    let base_sample = textureSample(base_tex, base_sampler, in.uv);
    let shade_sample = textureSample(shade_tex, base_sampler, in.uv);

    let alpha_cutoff = mat.params0.x;
    let is_mask = mat.params0.y;
    let is_blend = mat.params0.z;
    let shading_shift = mat.params1.x;
    let shading_toony = mat.params1.y;
    let gi_eq = mat.params1.z;
    let is_skin = mat.params1.w;

    var out_alpha = base_sample.a * mat.base_color.a;
    if (is_mask > 0.5) {
        let fw = max(fwidth(out_alpha), 0.0005);
        out_alpha = clamp((out_alpha - alpha_cutoff) / fw + 0.5, 0.0, 1.0);
        if (out_alpha < 0.05) {
            discard;
        }
    } else if (is_blend < 0.5) {
        out_alpha = 1.0;
    }

    let n = normalize(in.world_normal);
    let l = normalize(cam.light_dir.xyz);
    let v = normalize(cam.camera_pos.xyz - in.world_pos);

    // Authentic VRM 1.0 VRMC_materials_mtoon shading equation:
    // Uses each material's real shadeMultiplyTexture, shadeColorFactor,
    // shadingShiftFactor (+0.71 on face, -0.05 on body/neck), and shadingToonyFactor.
    let lit_col = base_sample.rgb * mat.base_color.rgb;
    let shade_col = shade_sample.rgb * mat.shade_color.rgb;

    let raw_shading = dot(n, l) + shading_shift;
    let half_feather = max(1.0 - shading_toony, 0.01);
    let shading = clamp((raw_shading + half_feather) / (2.0 * half_feather), 0.0, 1.0);

    // Balanced direct + ambient irradiance (matches Three.js MToon without washing out fair skin
    // against a dark UI background). Slightly warmer & gentler exposure on skin materials.
    let direct_color = mix(shade_col, lit_col, shading);
    let gi_color = mix(shade_col, lit_col, mix(0.5, 0.72, gi_eq));
    let exposure = select(vec3<f32>(0.88, 0.88, 0.89), vec3<f32>(0.78, 0.76, 0.75), is_skin > 0.5);
    let shaded = (direct_color * 0.68 + gi_color * 0.32) * exposure;

    // Ultra-subtle neutral edge sheen ONLY on lit non-blended materials
    let view_dot = max(dot(n, v), 0.0);
    let fresnel = pow(1.0 - view_dot, 5.0) * shading * (1.0 - is_blend);
    let rim = cam.rim_color.rgb * fresnel * cam.rim_color.a;

    return vec4<f32>(shaded + rim, out_alpha);
}

@fragment
fn fs_outline(in: VertexOut) -> @location(0) vec4<f32> {
    let base_sample = textureSample(base_tex, base_sampler, in.uv);
    if (mat.params0.y > 0.5 && (base_sample.a * mat.base_color.a) < mat.params0.x) {
        discard;
    }
    let lit = base_sample.rgb * mat.base_color.rgb * 0.78;
    let col = mat.outline_color.rgb * mix(vec3<f32>(1.0), lit, mat.outline_color.a);
    return vec4<f32>(col, 1.0);
}
