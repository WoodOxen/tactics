"""Optional EGL rasterization of aligned camera measurements."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image

from tactics.scenes import SceneFrame, graph, instance_index, semantic_index

from .lighting import _LIGHTING, _ShadowMap
from .readback import _Readback
from .renderer import RenderResult, RenderView, _MotionFrame

if TYPE_CHECKING:
    import moderngl
    import trimesh

# ModernGL accepts the OpenGL internal format enum. Sampling GL_SRGB8 decodes
# the color channels to linear light before filtering and applying the factor.
_GL_SRGB8 = 0x8C41

_VERTEX = """
#version 330
uniform mat4 clip_from_mesh[16];
uniform mat4 previous_clip[16];
uniform mat3 world_linear[16];
uniform vec2 node_ids[16];
uniform bool use_overrides;
uniform vec4 overrides[32];
uniform mat3 world_from_xyw;
uniform mat4 light_from_camera;
in vec3 position;
in vec2 uv;
out vec2 texcoord;
out vec3 local_offset;
out vec4 reference;
out vec3 to_camera;
out vec3 shadow_coord;
flat out vec2 nodes;
flat out vec4 tint;
flat out vec3 emission;
void main() {
    gl_Position = clip_from_mesh[gl_InstanceID] * vec4(position, 1.0);
    to_camera = -world_from_xyw * gl_Position.xyw;
    shadow_coord = (light_from_camera * vec4(-to_camera, 1.0)).xyz * 0.5 + 0.5;
    // Drop the translation before differentiating to retain metre-scale precision.
    local_offset = world_linear[gl_InstanceID] * position;
    reference = previous_clip[gl_InstanceID] * vec4(position, 1.0);
    nodes = node_ids[gl_InstanceID];
    tint = use_overrides ? overrides[2 * gl_InstanceID] : vec4(1, 1, 1, 0);
    emission = use_overrides ? overrides[2 * gl_InstanceID + 1].rgb : vec3(0);
    // Trimesh UVs start at the bottom left. Pillow uploads the top row first.
    texcoord = vec2(uv.x, 1.0 - uv.y);
}
"""

_FRAGMENT = (
    "#version 330\n"
    + _LIGHTING
    + """
uniform vec3 rgb;
uniform sampler2D base_color;
uniform bool textured;
uniform sampler2D previous_surface;
in vec2 texcoord;
in vec3 local_offset;
in vec4 reference;
flat in vec2 nodes;
flat in vec4 tint;
flat in vec3 emission;
layout(location = 0) out vec3 base_rgb;
layout(location = 1) out vec2 surface;
layout(location = 2) out vec3 normal_world;
layout(location = 3) out vec2 motion;

vec2 displacement() {
    vec2 invalid = vec2(uintBitsToFloat(0x7fc00000u));
    // Project the interpolated surface point, not the triangle's screen-space corners.
    float z = reference.w;
    float tolerance = 0.0001 * z + 0.5 * fwidth(z);
    if (nodes.y == 0.0 || z <= 0.0 || abs(reference.z) > z) return invalid;
    vec2 size = vec2(textureSize(previous_surface, 0));
    vec2 pixel = (reference.xy / z * vec2(0.5, -0.5) + 0.5) * size;
    if (any(lessThan(pixel, vec2(0))) || any(greaterThanEqual(pixel, size))) return invalid;
    vec2 old = texelFetch(previous_surface, ivec2(pixel), 0).rg;
    if (old.y != nodes.y || abs(old.x - z) > tolerance) return invalid;
    vec2 delta = vec2(gl_FragCoord.x, size.y - gl_FragCoord.y) - pixel;
    return mix(delta, vec2(0), lessThan(abs(delta), vec2(0.0001)));
}

vec3 srgb_bytes(vec3 linear_rgb) {
    vec3 srgb = mix(1.055 * pow(linear_rgb, vec3(1.0 / 2.4)) - 0.055,
                    12.92 * linear_rgb, lessThanEqual(linear_rgb, vec3(0.0031308)));
    return round(clamp(srgb, 0.0, 1.0) * 255.0);
}

void main() {
    // Clip w is camera X in metres. Avoid reconstructing it from quantized depth.
    surface = vec2(1.0 / gl_FragCoord.w, nodes.x);
    vec3 n = normalize(cross(dFdx(local_offset), dFdy(local_offset)));
    normal_world = gl_FrontFacing ? n : -n;
    motion = displacement();
    vec3 texel = textured ? texture(base_color, texcoord).rgb : vec3(1);
    vec3 base = (rgb / 255.0) * texel;
    if (lit || tint != vec4(1, 1, 1, 0) || emission != vec3(0)) {
        vec3 linear = (textured ? base : linear_color(base)) * tint.rgb;
        if (tint.w > 0.0) {
            // Replace the paint hue before lighting. The final 1x1 mip
            // supplies the reference luminance for local texture contrast.
            linear = tint.rgb;
            if (textured) {
                vec3 luma = vec3(0.2126, 0.7152, 0.0722);
                float mean = dot(textureLod(base_color, vec2(0.5), 32.0).rgb, luma);
                if (mean > 0.0) linear *= dot(texel, luma) / mean;
            }
        }
        if (lit) linear = illuminate(linear, n, texcoord);
        base_rgb = srgb_bytes(linear + emission) / 255.0;
    } else {
        base_rgb = textured ? srgb_bytes(base) / 255.0 : base;
    }
}
"""
)


def _project(corners, matrices):
    clip = matrices @ corners.swapaxes(1, 2)
    # Allow for float32 matrix-vector rounding, including cancellation for
    # large world coordinates. Never divide by w for boxes crossing the eye.
    scale = np.abs(matrices) @ np.abs(corners).max(axis=1)[..., None]
    margin = 8 * np.finfo(np.float32).eps * scale.max(axis=1, keepdims=True)
    return clip, margin


def _visible(clip, margin):
    """Keep boxes unless all eight corners lie beyond one clip plane."""
    w = clip[:, 3:] + margin
    xyz = clip[:, :3]
    return ((xyz <= w).any(axis=2) & (xyz >= -w).any(axis=2)).all(axis=1)


def _rectangles(clip, margin, view):
    """Conservative screen bounds for deciding which draws can change order."""
    w = clip[:, 3:]
    valid = (w > margin).all(axis=2)
    xy = np.divide(clip[:, :2], w, out=np.zeros_like(clip[:, :2]), where=w > margin)
    # Clipping to NDC bounds the sensitivity to errors in w. Include an
    # extra pixel for rasterization and cover the whole screen across the eye.
    pad = 2 * margin[:, 0] / np.maximum(w.min(axis=2) - margin[:, 0], 1e-30)
    pad = pad + np.array([2 / view.width, 2 / view.height])
    low = np.where(valid, xy.min(axis=2) - pad, -np.inf)
    high = np.where(valid, xy.max(axis=2) + pad, np.inf)
    return np.column_stack((low, high)).tolist()


def _batches(entries, visible, rectangles, limit):
    """Move a draw to an earlier batch only across disjoint screen regions."""
    latest = {}
    groups = []
    for i, index in enumerate(visible):
        key = id(entries[index])
        prior = latest.get(key)
        # Bound the search even when thousands of placements share one mesh.
        if prior is not None and i - prior[0] <= 64:
            start, group = prior
            left, bottom, right, top = rectangles[i]
            if len(group) < limit and all(
                x1 < left or x0 > right or y1 < bottom or y0 > top
                for j, (x0, y0, x1, y1) in enumerate(rectangles[start + 1 : i], start + 1)
                if entries[visible[j]] is not entries[index]
            ):
                group.append(index)
                continue
        group = [index]
        groups.append(group)
        latest[key] = i, group
    return groups


@dataclass(frozen=True, slots=True)
class DrawStats:
    """Camera pass submissions after frustum culling, before pixel occlusion.

    Triangles and visible nodes count every instance. One draw may submit
    multiple instances of a shared mesh. Shadow passes are excluded.
    """

    triangles: int
    visible_nodes: int
    draws: int


@dataclass(slots=True)
class _Mesh:
    """One local bounding box and lazy GPU upload for all placements of a mesh."""

    mesh: trimesh.Trimesh
    version: tuple[int, int, int | None]
    corners: np.ndarray
    triangles: int
    vao: moderngl.VertexArray | None = None
    positions: moderngl.Buffer | None = None
    shadow_vao: moderngl.VertexArray | None = None
    buffers: ExitStack = field(default_factory=ExitStack)


@dataclass(frozen=True, slots=True)
class _Material:
    """Sampler bindings for one material, independent of the light direction."""

    color: tuple
    base: moderngl.Texture | None
    factors: tuple[float, float] | None = None
    orm: moderngl.Texture | None = None
    packed: bool = False

    def _bind(self, program):
        program["rgb"].value = self.color
        program["textured"].value = self.base is not None
        if self.base is not None:
            self.base.use(location=0)
        if self.factors is not None:
            program["roughness_metallic"].value = self.factors
            program["has_orm"].value = self.orm is not None
            program["packed_occlusion"].value = self.packed
            if self.orm is not None:
                self.orm.use(location=3)


@dataclass(slots=True)
class _DrawList:
    """Shared world transforms and lazy material bindings for one geometry version."""

    nodes: list
    entries: list[_Mesh]
    poses: np.ndarray
    corners: np.ndarray
    labels: _Labels
    materials: dict[tuple[int, bool], _Material] = field(default_factory=dict)
    views: dict = field(default_factory=dict)


@dataclass(slots=True)
class _Labels:
    """Translate transient draw indices to stable instance and semantic codes."""

    nodes: dict
    semantic: np.ndarray
    instance: np.ndarray
    catalog: dict


def _labels(world, nodes, entries):
    info = {node: data for node, _, data in graph.geometry_nodes(world)}
    labels = _Labels({}, np.zeros(len(nodes) + 1, "u2"), np.zeros(len(nodes) + 1, "u4"), {})
    for i, (node, entry) in enumerate(zip(nodes, entries, strict=True), 1):
        data = info.get(node, {})
        key = data.get("instance_id") or str(node)
        code = instance_index(key)
        if labels.catalog.setdefault(code, key) != key:
            raise ValueError(f"Instance ID collision: {key!r} and {labels.catalog[code]!r}")
        labels.semantic[i] = semantic_index(data.get("semantic") or "unknown")
        labels.instance[i] = code
        # A part can move independently of its root. Reject changed topology and LOD.
        labels.nodes[node, key, entry.version[:2]] = i
    return labels


def _result(scene, labels, view, pixels, matrices):
    rgb, surface, normals, motion = pixels
    indices = surface[..., 1].astype(np.int32)
    depth = surface[..., 0].copy()
    background = indices == 0
    # Keep the shared framebuffer clear at zero for surface IDs and normals.
    if scene.environment.background_rgb != (0, 0, 0):
        rgb[background] = scene.environment.background_rgb
    depth[background] = np.inf
    motion[background] = np.nan
    surface.setflags(write=False)
    matrices.setflags(write=False)
    return RenderResult(
        rgb,
        depth,
        normals=normals,
        semantic=labels.semantic[indices],
        instance=labels.instance[indices],
        instance_catalog=labels.catalog,
        motion_px=motion,
        motion_from_ms=view._previous.timestamp_ms if view._previous else None,
        _motion=_MotionFrame(scene.timestamp_ms, surface, MappingProxyType(labels.nodes), matrices),
    )


class OpenGLRenderer:
    """Render opaque triangles into a private OpenGL 3.3 EGL context.

    Known solar angles enable ambient light and directional shadows. Otherwise
    render unlit base colors. Meshes without a base texture and all meshes in
    textured=False mode use their main color. Meshes and images
    share uploads across placements and views while present in the scene.
    Treat images as immutable. Replace the image object to change a texture.
    Use as a context manager or call close() after the last view.
    """

    def __init__(self, *, textured: bool = True) -> None:
        try:
            import moderngl
        except ImportError as exc:
            raise ImportError("Install tactics[opengl] to use OpenGLRenderer") from exc

        self._textured = textured
        self._prepared: _DrawList | None = None
        self._submissions = ()
        self._version = None
        self._meshes: dict[int, _Mesh] = {}
        self._textures: dict[tuple[int, bool], tuple[Image.Image, moderngl.Texture]] = {}
        self._surface = None
        self._shadows = None
        try:
            self._ctx = moderngl.create_standalone_context(backend="egl", require=330)
        except Exception as exc:
            raise RuntimeError("OpenGLRenderer requires an EGL driver with OpenGL 3.3") from exc
        try:
            with self._ctx as ctx:
                self._device = ctx.info["GL_RENDERER"]
                ctx.enable(moderngl.DEPTH_TEST)
                self._program = ctx.program(vertex_shader=_VERTEX, fragment_shader=_FRAGMENT)
                self._program["base_color"].value = 0
                self._program["previous_surface"].value = 1
                self._program["shadow_map"].value = 2
                self._program["orm"].value = 3
                self._readback = _Readback(ctx)
                self._transforms = np.zeros(
                    (self._program["clip_from_mesh"].array_length, 4, 4), "f4"
                )
                self._prior = np.zeros_like(self._transforms)
                self._linear = np.zeros((len(self._transforms), 3, 3), "f4")
                self._indices = np.zeros((len(self._transforms), 2), "f4")
                self._overrides = np.zeros((len(self._transforms), 2, 4), "f4")
        except Exception:
            self._ctx.release()
            raise

    @property
    def device(self) -> str:
        """Return the active driver's GL_RENDERER string."""
        return self._device

    @property
    def draw_stats(self) -> tuple[DrawStats, ...]:
        """Count submissions from the last render or render_many, in input order.

        Empty before rendering, after a failed render or after close. Count
        lazily so uninstrumented callers do not traverse the draw groups again.
        """
        return tuple(
            DrawStats(
                triangles=sum(entries[group[0]].triangles * len(group) for group in groups),
                visible_nodes=sum(map(len, groups)),
                draws=len(groups),
            )
            for entries, groups in self._submissions
        )

    def __enter__(self) -> OpenGLRenderer:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Release all mesh buffers, textures, the program and the EGL context."""
        if self._ctx is not None:
            with self._ctx:
                self._submissions = ()
                self._prepared = None
                self._version = None
                self._readback._close()
                if self._surface is not None:
                    self._surface.release()
                self._release_unused(set(), set())
                if self._shadows is not None:
                    self._shadows._close()
                    self._shadows = None
                self._program.release()
            self._ctx.release()
            self._ctx = None

    def _texture(self, image: Image.Image, *, srgb: bool) -> moderngl.Texture:
        # Keep the image alive with its upload so Python cannot reuse its ID.
        key = id(image), srgb
        if key not in self._textures:
            pixels = image.convert("RGB").tobytes()
            texture = self._ctx.texture(
                image.size, 3, pixels, internal_format=_GL_SRGB8 if srgb else None
            )
            try:
                texture.build_mipmaps()
            except Exception:
                texture.release()
                raise
            self._textures[key] = (image, texture)
        return self._textures[key][1]

    def _release_unused(self, meshes: set[int], images: set[tuple[int, bool]]) -> None:
        for key in self._meshes.keys() - meshes:
            self._meshes.pop(key).buffers.close()
        for key in self._textures.keys() - images:
            _, texture = self._textures.pop(key)
            texture.release()

    def _prepare(self, mesh: trimesh.Trimesh, node: str, images: set[tuple[int, bool]]) -> None:
        """Validate once per change, keeping the mesh alive with its identity key."""
        import trimesh

        if not isinstance(mesh, trimesh.Trimesh) or not len(mesh.faces):
            raise ValueError(f"Node {node!r} requires a non-empty triangle mesh")
        base, orm = self._images(mesh)
        uv = None
        for image, srgb in ((base, True), (orm, False)):
            if image is None:
                continue
            if not isinstance(image, Image.Image) or min(image.size) < 1:
                raise ValueError(f"Invalid material texture at node {node!r}")
            images.add((id(image), srgb))
        if base is not None or orm is not None:
            uv = mesh.visual.uv
            if uv is None or uv.shape != (len(mesh.vertices), 2):
                raise ValueError(f"Expected finite UVs for every vertex at node {node!r}")

        # Trimesh tracks array edits and caches hashes until the data changes.
        version = (hash(mesh.vertices), hash(mesh.faces), None if uv is None else hash(uv))
        cached = self._meshes.get(id(mesh))
        if cached is not None and cached.version == version:
            return
        if mesh.faces.min() < 0 or mesh.faces.max() >= len(mesh.vertices):
            raise ValueError(f"Invalid triangle indices at node {node!r}")
        if not np.isfinite(np.asarray(mesh.vertices, dtype="f4")).all():
            raise ValueError(f"Non-finite geometry at node {node!r}")
        if uv is not None and not np.isfinite(np.asarray(uv, dtype="f4")).all():
            raise ValueError(f"Expected finite UVs for every vertex at node {node!r}")
        corners = trimesh.bounds.corners(mesh.bounds).astype("f4")
        if cached is not None:
            cached.buffers.close()
        self._meshes[id(mesh)] = _Mesh(
            mesh, version, np.column_stack((corners, np.ones(8))), len(mesh.faces)
        )

    def _images(self, mesh):
        material = getattr(mesh.visual, "material", None) if self._textured else None
        return (
            getattr(material, "baseColorTexture", None),
            getattr(material, "metallicRoughnessTexture", None),
        )

    def _upload(self, entry: _Mesh) -> None:
        mesh = entry.mesh
        with ExitStack() as buffers:
            positions = self._ctx.buffer(np.ascontiguousarray(mesh.vertices, dtype="f4"))
            buffers.callback(positions.release)
            content = [(positions, "3f", "position")]
            if entry.version[2] is not None:
                coords = self._ctx.buffer(np.ascontiguousarray(mesh.visual.uv, dtype="f4"))
                buffers.callback(coords.release)
                content.append((coords, "2f", "uv"))
            indices = self._ctx.buffer(np.ascontiguousarray(mesh.faces, dtype="u4"))
            buffers.callback(indices.release)
            entry.vao = self._ctx.vertex_array(self._program, content, index_buffer=indices)
            entry.positions = positions
            buffers.callback(entry.vao.release)
            entry.buffers = buffers.pop_all()

    def _material(self, mesh, node, lit):
        material = getattr(mesh.visual, "material", mesh.visual)
        image, orm = self._images(mesh)
        if image is None:
            color = material.main_color
            if color is None:
                raise ValueError(f"Node {node!r} requires a single material or mesh color")
            color = tuple(color[:3])
        else:
            # Trimesh stores glTF's linear factor as bytes. Missing means unit gain.
            factor = material.baseColorFactor
            color = (255, 255, 255) if factor is None else tuple(factor[:3])
        base = None if image is None else self._texture(image, srgb=True)
        if not lit:
            return _Material(color, base)
        roughness = getattr(material, "roughnessFactor", None)
        metallic = getattr(material, "metallicFactor", None)
        factors = (
            1.0 if roughness is None else roughness,
            float(orm is not None) if metallic is None else metallic,
        )
        packed = orm is not None and orm is getattr(material, "occlusionTexture", None)
        data = None if orm is None else self._texture(orm, srgb=False)
        return _Material(color, base, factors, data, packed)

    def _draw_list(self, world: trimesh.Scene) -> _DrawList:
        snapshot = graph._snapshot(world)
        previous = None
        if snapshot is not None and self._prepared is not None:
            if snapshot.changes is self._version:
                return self._prepared
            if snapshot.previous is self._version:
                previous = dict(zip(self._prepared.nodes, self._prepared.poses, strict=True))
        # Preparation can release obsolete buffers, including on an invalid frame.
        self._prepared = self._version = None
        active: set[int] = set()
        images: set[tuple[int, bool]] = set()
        nodes, entries, poses = [], [], []
        try:
            for node, mesh, pose in graph._mesh_poses(world, previous):
                nodes.append(node)
                key = id(mesh)
                if key not in active:
                    self._prepare(mesh, node, images)
                    active.add(key)
                entries.append(self._meshes[key])
                poses.append(pose)
        finally:
            self._release_unused(active, images)
        draws = _DrawList(
            nodes,
            entries,
            np.asarray(poses).reshape(-1, 4, 4),
            np.asarray([e.corners for e in entries]),
            _labels(world, nodes, entries),
        )
        if snapshot is not None:
            self._prepared = draws
            self._version = snapshot.changes
        return draws

    def _commands(self, draws, view, projection, batch):
        matrices = (projection @ draws.poses).astype("f4")
        if not np.isfinite(matrices).all():
            invalid = np.flatnonzero(~np.isfinite(matrices).all(axis=(1, 2)))[0]
            raise ValueError(f"Non-finite geometry at node {draws.nodes[invalid]!r}")
        clip, margin = _project(draws.corners, matrices)
        visible = np.flatnonzero(_visible(clip, margin))
        if batch and len(visible):
            bounds = _rectangles(clip[visible], margin[visible], view)
            groups = _batches(draws.entries, visible, bounds, len(self._transforms))
        else:
            groups = [[i] for i in visible]
        return matrices, groups

    def _draw(self, draws, view, previous_views, lit, colors):
        if not draws.entries:
            return np.empty((0, 4, 4), dtype="f4"), ()
        projection = view.clip_from_world()
        if previous_views is None:
            matrices, groups = self._commands(draws, view, projection, False)
        else:
            # Only keep commands for the last batch. Even with an identical
            # projection, pixels are drawn and transferred again on every call.
            key = (view.width, view.height, projection.tobytes())
            commands = previous_views.get(key)
            if commands is None:
                commands = self._commands(draws, view, projection, True)
            if len(draws.views) < 16:
                draws.views[key] = commands
            matrices, groups = commands
        transform = self._program["clip_from_mesh"]
        prior = view._previous
        old_ids = np.zeros(len(draws.nodes), dtype=np.int32)
        if prior is not None:
            size = (view.width, view.height)
            if self._surface is None or self._surface.size != size:
                if self._surface is not None:
                    self._surface.release()
                self._surface = self._ctx.texture(size, 2, dtype="f4")
            self._surface.write(prior.surface)
            self._surface.use(location=1)
            for key, index in draws.labels.nodes.items():
                old_ids[index - 1] = prior.nodes.get(key, 0)
        previous = None
        for group in groups:
            i = group[0]
            entry = draws.entries[i]
            if entry.vao is None:
                self._upload(entry)
            key = id(entry), lit
            if key not in draws.materials:
                draws.materials[key] = self._material(entry.mesh, draws.nodes[i], lit)
            material = draws.materials[key]
            if material != previous:
                material._bind(self._program)
                previous = material
            if len(group) == 1:
                self._transforms[0] = matrices[i].T
            else:
                self._transforms[: len(group)] = matrices[group].transpose(0, 2, 1)
            transform.write(self._transforms)
            for j, index in enumerate(group):
                old = old_ids[index]
                self._indices[j] = index + 1, old
                self._linear[j] = draws.poses[index, :3, :3].T
                if colors:
                    self._overrides[j] = colors.get(
                        draws.nodes[index], ((1, 1, 1, 0), (0, 0, 0, 0))
                    )
                if old:
                    self._prior[j] = prior.matrices[old - 1].T
            if colors:
                self._program["overrides"].write(self._overrides)
            self._program["previous_clip"].write(self._prior)
            self._program["node_ids"].write(self._indices)
            self._program["world_linear"].write(self._linear)
            entry.vao.render(instances=len(group))
        return matrices, groups

    def render(self, scene: SceneFrame, view: RenderView) -> RenderResult:
        """Return six aligned top-down channels, with axial depth in metres."""
        return self._render_views(scene, (view,))[0]

    def render_many(
        self, scene: SceneFrame, views: Sequence[RenderView]
    ) -> tuple[RenderResult, ...]:
        """Render one frame's calibrated views in order, draining all reads before return."""
        return self._render_views(scene, views)

    def _render_views(self, scene, views):
        self._submissions = ()
        if self._ctx is None:
            raise RuntimeError("OpenGLRenderer is closed")
        world = scene.scene_3d
        if world is None:
            raise ValueError("Request a 3D frame with Scene.update(..., build_3d=True)")
        if not views:
            return ()
        with self._ctx:
            draws = self._draw_list(world)
            # Geometry and batched commands may be shared by differently styled frames.
            colors = {
                node: ((*tint, root in scene.palette_instances), (*emission, 0))
                for root, parts in scene.appearance.items()
                for node, (tint, emission) in parts.items()
            }
            self._program["use_overrides"].value = bool(colors)
            sun = scene.environment.sun_direction
            self._program["lit"].value = sun is not None
            shadows = None
            if sun is not None:
                self._program["sun"].value = sun
                self._program["ambient_strength"].value = scene.environment.ambient_strength
                if sun[2] > 0 and draws.entries:
                    if self._shadows is None:
                        self._shadows = _ShadowMap(self._ctx)
                    shadows = self._shadows
                    shadows._update(draws, sun, self._upload)
            previous_views = draws.views if len(views) > 1 else None
            draws.views = {}
            # Keep the commands from the successful attempt, including on a
            # synchronous retry. Identical views have identical submissions.
            commands = {}

            def _draw_view(view):
                if shadows is not None:
                    shadows._bind_view(self._program, view)
                commands[view] = self._draw(draws, view, previous_views, sun is not None, colors)

            pixels = self._readback._render(views, _draw_view)
            results = tuple(
                _result(scene, draws.labels, view, arrays, commands[view][0])
                for view, arrays in zip(views, pixels, strict=True)
            )
            self._submissions = tuple((draws.entries, commands[view][1]) for view in views)
            return results
