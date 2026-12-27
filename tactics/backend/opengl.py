"""Optional EGL rasterization of flat mesh colors and optical-axis depth."""

from __future__ import annotations

from contextlib import ExitStack
from types import TracebackType

import numpy as np

from tactics.scene import SceneFrame

from .renderer import RenderResult, RenderView

_VERTEX = """
#version 330
uniform mat4 clip_from_mesh;
in vec3 position;
void main() {
    gl_Position = clip_from_mesh * vec4(position, 1.0);
}
"""

_FRAGMENT = """
#version 330
uniform vec3 rgb;
out vec4 color_depth;
void main() {
    // Clip w is camera X in metres. Avoid reconstructing it from quantized depth.
    color_depth = vec4(rgb, 1.0 / gl_FragCoord.w);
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

    All placements use the mesh's main RGB color, ignoring textures, lighting
    and transparency. Use as a context manager or call close() after the last view.
    """

    def __init__(self) -> None:
        try:
            import moderngl
        except ImportError as exc:
            raise ImportError("Install tactics[opengl] to use OpenGLRenderer") from exc

        try:
            self._ctx = moderngl.create_standalone_context(backend="egl", require=330)
        except Exception as exc:
            raise RuntimeError("OpenGLRenderer requires an EGL driver with OpenGL 3.3") from exc
        try:
            with self._ctx as ctx:
                ctx.enable(moderngl.DEPTH_TEST)
                self._program = ctx.program(vertex_shader=_VERTEX, fragment_shader=_FRAGMENT)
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
        """Release the program and EGL context. Safe to call more than once."""
        if self._ctx is not None:
            with self._ctx:
                self._program.release()
            self._ctx.release()
            self._ctx = None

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
                material = getattr(mesh.visual, "material", mesh.visual)
                color = material.main_color
                if color is None:
                    raise ValueError(f"Node {node!r} requires a single material or mesh color")
                self._program["rgb"].value = tuple(color[:3])
                self._program["clip_from_mesh"].write((clip @ pose).T.astype("f4").tobytes())
                with ExitStack() as buffers:
                    positions = ctx.buffer(vertices)
                    buffers.callback(positions.release)
                    indices = ctx.buffer(np.ascontiguousarray(mesh.faces, dtype=np.uint32))
                    buffers.callback(indices.release)
                    vao = ctx.simple_vertex_array(
                        self._program, positions, "position", index_buffer=indices
                    )
                    buffers.callback(vao.release)
                    vao.render()
            data = target.read(components=4, dtype="f4")
        pixels = np.frombuffer(data, np.float32).reshape(view.height, view.width, 4)[::-1]
        depth = pixels[..., 3].copy()
        depth[depth == 0] = np.inf
        return RenderResult(rgb=pixels[..., :3].astype(np.uint8), depth_m=depth)
