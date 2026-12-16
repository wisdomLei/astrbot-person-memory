# 第三方组件与致谢

本仓库以 GNU AGPL-3.0 发布（见 [LICENSE](LICENSE)）。以下第三方组件随仓库分发或作为设计参考，
其许可与版权归各自作者所有。

## 随仓库分发的前端库

`memory_person` 的 3D 记忆星系页面（`plugins/memory_person/views/memory/galaxy.html`）离线加载
以下本地 vendor 文件，不依赖公网 CDN：

| 文件 | 组件 | 版本 | 许可证 | 版权方 / 说明 |
| --- | --- | --- | --- | --- |
| `plugins/memory_person/views/memory/assets/vendor/three.min.js` | [three.js](https://threejs.org/) | r160（构建内 `REVISION = "160"`） | MIT | Copyright © 2010-2023 Three.js Authors（文件头 `@license` 声明，SPDX-License-Identifier: MIT） |
| `plugins/memory_person/views/memory/assets/vendor/3d-force-graph.min.js` | [3d-force-graph](https://github.com/vasturiano/3d-force-graph) | 1.73.4（文件头 `// Version 1.73.4`） | MIT | 版权方 Vasco Asturiano（vasturiano）；该压缩 bundle 内还包含 three.js r168 等上游依赖，均按其各自 MIT 许可证分发，详见上游仓库与 bundle 头部声明 |

> 版本信息取自文件头与构建常量；未发现额外版权声明时以上游仓库 LICENSE 为准。

### MIT License（适用于上述组件）

```text
MIT License

Copyright (c) Three.js Authors
Copyright (c) Vasco Asturiano

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 运行平台

- [AstrBot](https://github.com/AstrBotDevs/AstrBot)（AGPL-3.0）：本仓库的两个插件运行在 AstrBot
  4.30.x 上，仅调用其公开插件 API；AstrBot 源码不包含在本仓库中。

## 设计与灵感致谢

- 作者本人的私有项目 `wx-bot`：`memory_person` 的部分交互设计、记忆引导语、每日摘要提示词与
  检索/去重评分常量移植自该项目；按 AGPL-3.0 在本仓库开源，不包含其源码或私有路径。
- 3d-memory-sea（MIT）与 LivingMemory：记忆星系的交互思路受二者启发；本仓库**未复制**
  其代码或资源，前端实现与第三方库见上表（仅 three.js 与 3d-force-graph）。

## 许可文本要求

AGPL-3.0 全文见 [LICENSE](LICENSE)；MIT 全文见上文。若后续更新 vendor 文件，请同步更新本文件
中的版本与许可证信息。
