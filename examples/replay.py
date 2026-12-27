"""Replay a synthetic road crossing. Requires only the installed tactics package."""

from math import pi

from tactics import AgentState2D, Map2D, MapFeature2D, Replay, WorldState2D
from tactics.scene import SceneBuilder


def crossing() -> Replay:
    road = Map2D(
        revision="crossing-v1",
        features=(MapFeature2D("lane-1", "road", ((-8, -2), (8, -2), (8, 2), (-8, 2))),),
    )
    frames = []
    for i in range(3):
        time_s = i * 0.5
        ego = AgentState2D(
            "ego",
            "car",
            position_m=(-5 + 2 * time_s, 0),
            yaw_rad=0,
            velocity_mps=(2, 0),
            footprint_m=((-2, -1), (2, -1), (2, 1), (-2, 1)),
            footprint_source="synthetic",
            reference_point="center",
        )
        agents = [ego]
        if i > 0:
            agents.append(
                AgentState2D(
                    "walker",
                    "pedestrian",
                    position_m=(3, -2 + time_s),
                    yaw_rad=pi / 2,
                    velocity_mps=(0, 1),
                    radius_m=0.3,
                    footprint_source="synthetic",
                    reference_point="center",
                )
            )
        frames.append(
            WorldState2D(
                "crossing", i, time_s, road, tuple(agents), ego_id="ego", source="synthetic"
            )
        )
    return Replay(frames)


def main() -> None:
    builder = SceneBuilder()
    for world in crossing():
        scene = builder.update(world)
        ids = ", ".join(item.agent.agent_id for item in scene.instances)
        print(f"{world.simulation_time_s:.1f} s | {ids} | ego at {world.agent('ego').position_m} m")


if __name__ == "__main__":
    main()
