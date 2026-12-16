struct CameraUniform {
    view_proj: mat4x4<f32>,
    camera_pos: vec4<f32>,
    light_dir: vec4<f32>,
    rim_color: vec4<f32>,
};

struct MaterialUniform {
    base_color: vec4<f32>,
    shade_color: vec4<f32>,
    alpha_cutoff: f32,
    is_mask: f32,
    is_blend: f32,
    is_face: f32,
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

    var out_alpha = albedo.a;
    if (mat.is_mask > 0.5) {
        // Anti-aliased alpha-to-coverage cutout for silky hair & cloth edges under 4x MSAA
        let fw = max(fwidth(albedo.a), 0.0005);
        out_alpha = clamp((albedo.a - mat.alpha_cutoff) / fw + 0.5, 0.0, 1.0);
        if (out_alpha < 0.05) {
            discard;
        }
    } else if (mat.is_blend < 0.5) {
        out_alpha = 1.0;
    }

    let n = normalize(in.world_normal);
    let l = normalize(cam.light_dir.xyz);
    let v = normalize(cam.camera_pos.xyz - in.world_pos);

    // MToon-style linear anime shading with distinct face/jawline/neck depth:
    // High-angle key light casts clean soft shadows under the chin and onto the neck.
    let ndotl = dot(n, l);
    let toon = smoothstep(-0.18, 0.30, ndotl);

    // Subtle downward-normal occlusion accentuates the chin-to-neck crease and collar
    let under_ao = mix(0.72, 1.0, smoothstep(-0.68, 0.18, n.y));
    // Gentle grazing contour darkening keeps the jawline & cheekbones readable against the neck
    let view_dot = max(dot(n, v), 0.0);
    let contour = mix(0.84, 1.0, smoothstep(0.05, 0.42, view_dot));

    // Combine material's MToon shadeColorFactor with natural linear shadow depth
    // (0.56 linear ~= 0.77 sRGB, avoiding the previous washed-out 0.80 linear / 0.91 sRGB)
    let base_shadow = mat.shade_color.rgb * vec3<f32>(0.58, 0.54, 0.58);
    let lit_gain = select(vec3<f32>(0.90, 0.89, 0.88), vec3<f32>(0.86, 0.85, 0.84), mat.is_face > 0.5);
    let shaded = albedo.rgb * mix(base_shadow, lit_gain, toon) * under_ao * contour;

    // Gentle highlight roll-off so fair anime skin never clips flat white
    let soft_lit = shaded / (vec3<f32>(1.0) + shaded * 0.14);

    // Ultra-subtle neutral rim ONLY on lit opaque edges (zero neon halo on transparent meshes)
    let fresnel = pow(1.0 - view_dot, 4.5) * toon * (1.0 - mat.is_blend);
    let rim = cam.rim_color.rgb * fresnel * cam.rim_color.a;

    return vec4<f32>(soft_lit + rim, out_alpha);
}
