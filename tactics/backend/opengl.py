"""Optional EGL rasterization of unlit base colors and optical-axis depth."""

from __future__ import annotations

from contextlib import ExitStack
from types import TracebackType
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image

from tactics.scene import SceneFrame

from .renderer import RenderResult, RenderView

if TYPE_CHECKING:
    import moderngl
    import trimesh

# ModernGL accepts the OpenGL internal format enum. Sampling GL_SRGB8 decodes
# the color channels to linear light before filtering and applying the factor.
_GL_SRGB8 = 0x8C41

_VERTEX = """
#version 330
uniform mat4 clip_from_mesh;
in vec3 position;
in vec2 uv;
out vec2 texcoord;
void main() {
    gl_Position = clip_from_mesh * vec4(position, 1.0);
    // Trimesh UVs start at the bottom left. Pillow uploads the top row first.
    texcoord = vec2(uv.x, 1.0 - uv.y);
}
"""

_FRAGMENT = """
#version 330
uniform vec3 rgb;
uniform sampler2D base_color;
uniform bool textured;
in vec2 texcoord;
out vec4 color_depth;

vec3 srgb_bytes(vec3 linear_rgb) {
    vec3 srgb = mix(1.055 * pow(linear_rgb, vec3(1.0 / 2.4)) - 0.055,
                    12.92 * linear_rgb, lessThanEqual(linear_rgb, vec3(0.0031308)));
    return round(clamp(srgb, 0.0, 1.0) * 255.0);
}

void main() {
    vec3 color = rgb;
    if (textured) {
        color = srgb_bytes(texture(base_color, texcoord).rgb * (rgb / 255.0));
    }
    // Clip w is camera X in metres. Avoid reconstructing it from quantized depth.
    color_depth = vec4(color, 1.0 / gl_FragCoord.w);
}
"""

# Trimesh's frustum uses right, up, forward. Sensors use forward, left, up.
_FRUSTUM_FROM_SENSOR = np.array(
    [[0, -1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 0], [0, 0, 0, 1]], dtype=float
)


def _clip_from_world(view: RenderView) -> np.ndarray:
    from trimesh.transformations import clip_matrix

    # Map the four image edges to the near plane, with pixel rows increasing down.
    dx = view.near_m / view.fx_px
    dy = view.near_m / view.fy_px
    projection = clip_matrix(
        left=-view.cx_px * dx,
        right=(view.width - view.cx_px) * dx,
        bottom=(view.cy_px - view.height) * dy,
        top=view.cy_px * dy,
        near=view.near_m,
        far=view.far_m,
        perspective=True,
    )
    # Trimesh gives w = -Z. Flip all four coordinates so OpenGL sees positive
    # w equal to sensor X in metres, preserving the projected image and depth.
    return -projection @ _FRUSTUM_FROM_SENSOR @ np.linalg.inv(view.pose)


class OpenGLRenderer:
    """Render opaque triangles into a private OpenGL 3.3 EGL context.

    Sample PBR base color textures without lighting. Meshes without a texture
    and all meshes in textured=False mode use their main color. Treat shared
    images as immutable. Replace the image object to change a texture.
    Use as a context manager or call close() after the last view.
    """

    def __init__(self, *, textured: bool = True) -> None:
        try:
            import moderngl
        except ImportError as exc:
            raise ImportError("Install tactics[opengl] to use OpenGLRenderer") from exc

        self._textured = textured
        self._textures: dict[int, tuple[Image.Image, moderngl.Texture]] = {}
        try:
            self._ctx = moderngl.create_standalone_context(backend="egl", require=330)
        except Exception as exc:
            raise RuntimeError("OpenGLRenderer requires an EGL driver with OpenGL 3.3") from exc
        try:
            with self._ctx as ctx:
                ctx.enable(moderngl.DEPTH_TEST)
                self._program = ctx.program(vertex_shader=_VERTEX, fragment_shader=_FRAGMENT)
                self._program["base_color"].value = 0
        except Exception:
            self._ctx.release()
            raise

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
        """Release all textures, the program and the EGL context. Safe to repeat."""
        if self._ctx is not None:
            with self._ctx:
                self._release_unused(set())
                self._program.release()
            self._ctx.release()
            self._ctx = None

    def _texture(self, image: Image.Image) -> moderngl.Texture:
        # Keep the image alive with its upload so Python cannot reuse its ID.
        key = id(image)
        if key not in self._textures:
            pixels = image.convert("RGB").tobytes()
            texture = self._ctx.texture(image.size, 3, pixels, internal_format=_GL_SRGB8)
            try:
                texture.build_mipmaps()
            except Exception:
                texture.release()
                raise
            self._textures[key] = (image, texture)
        return self._textures[key][1]

    def _release_unused(self, active: set[int]) -> None:
        for key in self._textures.keys() - active:
            _, texture = self._textures.pop(key)
            texture.release()

    def _bind_material(
        self, mesh: trimesh.Trimesh, node: str, active: set[int]
    ) -> np.ndarray | None:
        """Set the draw's color uniforms and return UVs only for textured meshes."""
        material = getattr(mesh.visual, "material", mesh.visual)
        image = getattr(material, "baseColorTexture", None) if self._textured else None
        self._program["textured"].value = image is not None
        if image is None:
            color = material.main_color
            if color is None:
                raise ValueError(f"Node {node!r} requires a single material or mesh color")
            self._program["rgb"].value = tuple(color[:3])
            return None

        if not isinstance(image, Image.Image) or min(image.size) < 1:
            raise ValueError(f"Invalid base color texture at node {node!r}")
        uv = np.ascontiguousarray(mesh.visual.uv, dtype=np.float32)
        if uv.shape != (len(mesh.vertices), 2) or not np.isfinite(uv).all():
            raise ValueError(f"Expected finite UVs for every vertex at node {node!r}")
        # Trimesh stores glTF's linear factor as bytes. Missing means unit gain.
        factor = material.baseColorFactor
        self._program["rgb"].value = (255, 255, 255) if factor is None else tuple(factor[:3])
        self._texture(image).use(location=0)
        active.add(id(image))
        return uv

    def render(self, scene: SceneFrame, view: RenderView) -> RenderResult:
        """Return top-down RGB bytes and forward depth in metres, +inf on misses."""
        import trimesh

        if self._ctx is None:
            raise RuntimeError("OpenGLRenderer is closed")
        world = scene.scene_3d
        if world is None:
            raise ValueError("Request a 3D frame with Scene.update(..., build_3d=True)")
        clip = _clip_from_world(view)
        with self._ctx as ctx, ExitStack() as resources:
            active: set[int] = set()
            resources.callback(self._release_unused, active)
            target = ctx.simple_framebuffer((view.width, view.height), dtype="f4")
            resources.callback(target.depth_attachment.release)
            resources.callback(target.color_attachments[0].release)
            resources.callback(target.release)
            target.use()
            target.clear()
            for node in world.graph.nodes_geometry:
                pose, key = world.graph[node]
                mesh = world.geometry[key]
                if not isinstance(mesh, trimesh.Trimesh) or not len(mesh.faces):
                    raise ValueError(f"Node {node!r} requires a non-empty triangle mesh")
                if mesh.faces.min() < 0 or mesh.faces.max() >= len(mesh.vertices):
                    raise ValueError(f"Invalid triangle indices at node {node!r}")
                vertices = np.ascontiguousarray(mesh.vertices, dtype=np.float32)
                if not np.isfinite(vertices).all() or not np.isfinite(pose).all():
                    raise ValueError(f"Non-finite geometry at node {node!r}")
                uv = self._bind_material(mesh, node, active)
                self._program["clip_from_mesh"].write((clip @ pose).T.astype("f4").tobytes())
                with ExitStack() as buffers:
                    positions = ctx.buffer(vertices)
                    buffers.callback(positions.release)
                    content = [(positions, "3f", "position")]
                    if uv is not None:
                        coords = ctx.buffer(uv)
                        buffers.callback(coords.release)
                        content.append((coords, "2f", "uv"))
                    indices = ctx.buffer(np.ascontiguousarray(mesh.faces, dtype=np.uint32))
                    buffers.callback(indices.release)
                    vao = ctx.vertex_array(self._program, content, index_buffer=indices)
                    buffers.callback(vao.release)
                    vao.render()
            data = target.read(components=4, dtype="f4")
        pixels = np.frombuffer(data, np.float32).reshape(view.height, view.width, 4)[::-1]
        depth = pixels[..., 3].copy()
        depth[depth == 0] = np.inf
        return RenderResult(rgb=pixels[..., :3].astype(np.uint8), depth_m=depth)
