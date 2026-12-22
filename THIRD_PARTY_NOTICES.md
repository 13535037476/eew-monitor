# 第三方组件、数据与素材声明

本项目自身的代码和文档按 [LICENSE](LICENSE) 中的 **MIT + NO CLAUDE (MITNC-1.0)** 发布。

本文件列出项目中使用的第三方组件、数据源、语音与素材。它们**不属于** MITNC-1.0 的授权范围，各自保留原许可、版权与条款；本项目不对这些内容重新许可。若本文件与某个第三方文件自带的许可或声明不一致，以该第三方文件自带的许可或声明为准。

## 1. 语音与素材

- **EQuake 语音包**：`web/sounds/voice/` 中已标注语义的语音和提示音来自用户导入的 EQuake 语音包。其版权、许可与使用条件归 EQuake 项目及原权利人所有；本项目只按原项目条款使用，不将这些音频重新许可为 MITNC-1.0。未在语音包 `index.json` 中标注语义的文件不会加载或播放。

## 2. 地图与地理数据

- **Natural Earth**：海岸线、陆地多边形等基础地理数据（`https://www.naturalearthdata.com/`），属于公共领域数据；本项目基于其生成 `web/geo.js`、`web/geo_jp.js` 等简化文件，不改变原始数据的权利归属。

## 3. 实时数据源与接口

以下数据源、接口及其名称、商标和数据内容归各自提供方所有，适用其各自的服务条款、数据使用条款和许可。本项目仅通过公开接口读取或转发必要数据，不重新许可这些数据：

- 日本气象厅（JMA）：紧急地震速报、震度速报、长周期地震动、海啸警报/注意报等官方数据
- 美国地质调查局（USGS）：ShakeAlert 公开实时目录、FDSN 历史地震查询
- 意大利国家地球物理与火山研究所（INGV）：Early-Est 全球快速定位
- P2PQuake：日本震度观测点中继
- Wolfx：日本/中国/台湾地区多项预警与速报中继
- 台湾中央气象署（CWA）：地震速报
- IES Sinica：台湾 P-Alert 强震网
- ExpTech：TREM-Net 台湾即时震度
- CapQuake：中国预警网、日本 EEW、台湾 CWA 中继
- EQSC：日本气象厅紧急地震速报中继
- Jian Project：多源预警
- SeedLink：实时波形接口
- GlobalQuake：全球地震检测与解算
- 其他未逐项列出的公开镜像、接口或上游项目

这些来源的可用性、延迟、准确性和授权条件可能随时变化；生产或关键用途请以各机构官方渠道为准。

## 4. 运行库与打包依赖

应用和 Windows 安装包会包含或依赖以下第三方运行库。它们各自保留原许可，以下仅列项目名称及当前已知许可标识，具体条款以各项目发布包中的许可文件为准：

| 组件 | 许可标识 |
| --- | --- |
| Python | PSF License |
| PyInstaller | GPLv2-or-later with special exception |
| pywebview | BSD-3-Clause |
| pythonnet | MIT |
| Pillow | MIT-CMU |
| qrcode | BSD-3-Clause |
| pywin32 | PSF |
| requests | Apache-2.0 |
| urllib3 | MIT |
| certifi | MPL-2.0 |
| charset-normalizer | MIT |
| idna | BSD-3-Clause |
| Microsoft Edge WebView2 Runtime | Microsoft 软件许可条款 |

此外还可能包含上述库的传递依赖。它们的许可和声明随各自发布包提供；本项目不改变这些方的权利。

## 5. 第三方游戏、引擎与 SDK

当前仓库不包含第三方游戏、游戏引擎或商业 SDK。若后续引入第三方游戏、引擎、SDK 或素材，将在本文件中补充列明，且这些内容不在本项目的 MITNC-1.0 许可范围内。

## 6. 说明与更正

本项目不提供法律意见。若你是某个第三方组件、数据源、语音或素材的权利人，认为本项目的使用或列示需要调整，请通过仓库 Issues 联系维护者，我们会根据实际情况更正或移除相关内容。
