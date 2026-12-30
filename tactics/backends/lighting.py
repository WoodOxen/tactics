"""Fixed daylight and one world-space shadow map shared by the camera views."""

from contextlib import ExitStack

import numpy as np

_SIZE = 2048

_DEPTH_VERTEX = """
#version 330
uniform mat4 clip_from_mesh[16];
in vec3 position;
void main() {
    gl_Position = clip_from_mesh[gl_InstanceID] * vec4(position, 1.0);
}
"""

# The camera shader supplies a view-facing geometric normal for the opaque
# two-sided surface. The signed measurement normal is written independently.
_LIGHTING = """
uniform bool lit;
uniform vec3 sun;
uniform float ambient_strength;
uniform sampler2DShadow shadow_map;
uniform vec2 roughness_metallic;
uniform sampler2D orm;
uniform bool has_orm;
uniform bool packed_occlusion;
in vec3 to_camera;
in vec3 shadow_coord;

vec3 linear_color(vec3 srgb) {
    return mix(pow((srgb + 0.055) / 1.055, vec3(2.4)),
               srgb / 12.92, lessThanEqual(srgb, vec3(0.04045)));
}

vec3 illuminate(vec3 base, vec3 n, vec2 uv) {
    vec3 data = has_orm ? texture(orm, uv).rgb : vec3(1.0);
    vec3 ambient = ambient_strength * base * (packed_occlusion ? data.r : 1.0);
    float nl = dot(n, sun);
    if (sun.z <= 0.0 || nl <= 0.0) return ambient;

    // Linear comparison sampling filters the four neighbouring depth tests.
    float visibility = texture(shadow_map, shadow_coord);
    vec2 rm = clamp(roughness_metallic * data.gb, 0.0, 1.0);
    vec3 v = normalize(to_camera);
    vec3 h = normalize(v + sun);
    float nv = max(dot(n, v), 0.0);
    float nh = max(dot(n, h), 0.0);
    float vh = clamp(dot(v, h), 0.0, 1.0);
    // GGX with Schlick Fresnel and Smith masking. Sun strength includes pi.
    float a = max(rm.x * rm.x, 0.01);
    float a2 = a * a;
    float d = nh * nh * (a2 - 1.0) + 1.0;
    float masking = nl * sqrt(nv * nv * (1.0 - a2) + a2)
                  + nv * sqrt(nl * nl * (1.0 - a2) + a2);
    vec3 f0 = mix(vec3(0.04), base, rm.y);
    vec3 f = f0 + (1.0 - f0) * pow(1.0 - vh, 5.0);
    vec3 specular = f * (a2 / (d * d)) * (0.5 / masking);
    vec3 diffuse = (1.0 - f) * (1.0 - rm.y) * base;
    return ambient + visibility * nl * (diffuse + specular);
}
"""


def _light_projection(draws, direction):
    """Fit the entire snapshot, including casters outside every camera frustum."""
    from trimesh.geometry import align_vectors
    from trimesh.transformations import clip_matrix

    # Trimesh orthographic depth increases along +Z, away from the sun.
    rotation = align_vectors(-np.asarray(direction), [0, 0, 1])
    boxes = (rotation @ draws.poses)[:, :3] @ draws.corners.swapaxes(1, 2)
    lower = boxes.min(axis=(0, 2))
    upper = boxes.max(axis=(0, 2))
    # Keep the shadow grid anchored to the map as participants move. Reserve a
    # border for the depth filter and allow even a lone planar receiver.
    span = max(1.0, (upper[:2] - lower[:2]).max())
    texel = 2 ** np.ceil(np.log2(span / (_SIZE - 4)))
    x, y = np.round((lower[:2] + upper[:2]) / (2 * texel)) * texel
    r = texel * (_SIZE / 2)
    return clip_matrix(x - r, x + r, y - r, y + r, lower[2] - 1, upper[2] + 1) @ rotation


class _ShadowMap:
    """A depth-only pass. Its VAOs share the camera's mesh buffers and lifetime."""

    def __init__(self, ctx):
        self._ctx = ctx
        self._poses = None
        self._direction = None
        with ExitStack() as stack:
            self._program = ctx.program(
                vertex_shader=_DEPTH_VERTEX, fragment_shader="#version 330\nvoid main() {}"
            )
            stack.callback(self._program.release)
            self._depth = ctx.depth_texture((_SIZE, _SIZE))
            stack.callback(self._depth.release)
            self._target = ctx.framebuffer(depth_attachment=self._depth)
            stack.callback(self._target.release)
            self._resources = stack.pop_all()

    def _close(self):
        self._poses = None
        self._resources.close()

    def _update(self, draws, direction, upload):
        # Each new draw list owns a fresh pose array, even for an LOD-only
        # change. Only immutable snapshots can reuse that array across calls.
        if self._poses is not draws.poses or self._direction != direction:
            self._poses = None
            self._projection = _light_projection(draws, direction)
            self._target.use()
            self._target.clear()
            # Slope-scaled depth bias prevents self-shadowing on grazing faces.
            self._ctx.polygon_offset = (2.0, 4.0)
            try:
                self._draw(draws, upload)
            finally:
                self._ctx.polygon_offset = (0.0, 0.0)
            self._poses, self._direction = draws.poses, direction
        self._depth.use(location=2)

    def _bind_view(self, program, view):
        # Clip x, y and w fully determine the world displacement from the eye.
        # Keep the large camera translation out of float32 math.
        world_from_xyw = view._world_from_xyw()
        light = self._projection.copy()
        light[:, 3] = self._projection @ view.pose[:, 3]
        program["world_from_xyw"].write(world_from_xyw.T.astype("f4", order="C"))
        program["light_from_camera"].write(light.T.astype("f4", order="C"))

    def _draw(self, draws, upload):
        # Depth alone permits reordering every placement of a shared mesh.
        groups = {}
        for i, entry in enumerate(draws.entries):
            groups.setdefault(id(entry), []).append(i)
        uniform = self._program["clip_from_mesh"]
        transforms = np.empty((uniform.array_length, 4, 4), dtype="f4")
        matrices = (self._projection @ draws.poses).transpose(0, 2, 1)
        for group in groups.values():
            entry = draws.entries[group[0]]
            if entry.vao is None:
                upload(entry)
            if entry.shadow_vao is None:
                entry.shadow_vao = self._ctx.vertex_array(
                    self._program,
                    [(entry.positions, "3f", "position")],
                    index_buffer=entry.vao.index_buffer,
                )
                entry.buffers.callback(entry.shadow_vao.release)
            for start in range(0, len(group), len(transforms)):
                batch = group[start : start + len(transforms)]
                transforms[: len(batch)] = matrices[batch]
                uniform.write(transforms)
                entry.shadow_vao.render(instances=len(batch))
