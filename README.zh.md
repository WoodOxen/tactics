# Tactics

[English](README.md) · [模块与数据流](docs/architecture.md) · [Unity 历史版本](https://github.com/WoodOxen/tactics/tree/legacy/unity)

Tactics 是一个面向自动驾驶研究的 Python 仿真器。它接收带有时间戳的交通状态，构建同一时刻各个传感器共享的场景。[Tactics2D](https://github.com/WoodOxen/tactics2d) 提供二维交通仿真与参与者状态。

## 本地运行

Python 主线使用 `master`，开发与联调使用 `dev`。Unity 版本保留在 `legacy/unity`。

使用 Python 3.10 或更高版本。只需 Python 主线时，可以单独检出 `master`，避免下载旧 Unity 工程。

```sh
git clone --branch master --single-branch https://github.com/WoodOxen/tactics.git
cd tactics
python -m pip install .
python examples/replay.py
python -m unittest discover -s tests -v
```

示例使用合成数据，展示自车移动和行人进入场景。基础运行仅依赖 Python 标准库，无需 GPU、训练仓库或数据集。

## 当前能力

- `state` 保存只读地图、参与者、信号和时钟。缺失的测量值保留为未知。
- `adapters.sample_agents` 从调用方提供的 Tactics2D 参与者中按毫秒读取当前帧，支持传入实测尺寸与速度坐标修正。
- `episode.Replay` 支持顺序回放和按帧读取。`scene.SceneBuilder` 组织同帧场景实例，按身份关联资产。
- `sensor.Camera` 调用外部提供的渲染器。交互仿真、三维渲染、LiDAR 和生成式增强仍待实现。训练和模型导出由研究项目维护。

历史 Unity 分支及两处缺失的道路模型见[整合说明](https://github.com/WoodOxen/tactics/blob/legacy/unity/UNITY.md)。
