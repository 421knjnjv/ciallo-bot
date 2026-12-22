# emotion-core v1.0

情绪内核的零权重实现，按 `SPEC.md` 定稿落地。无第三方依赖，Python 3.8+。

## 快速验证

    cd emotion-core
    python3 -m unittest discover -s tests -v   # 29 项
    python3 demo.py                            # 一次完整交互，输出 D_t 与三轴

## 模块

| 文件 | 职责 |
|---|---|
| emotion/config.py | 全部常量：三轴基线、时间常数、增量表、阈值 |
| emotion/schemas.py | Event / Observation / Plan / Record 与校验 |
| emotion/dynamics.py | 衰减、√k 剂量、Σ|Δ| 封顶、clip |
| emotion/appraisal/rules.py | 分句、归属、否定/反问排除、信号与强度 |
| emotion/appraisal/lexicon_zh.py | 中文词表（104 行，覆盖偏窄，见下） |
| emotion/appraisal/cluster.py | 自适应窗口、话题键、簇计数 |
| emotion/appraisal/distress.py | 痛苦识别与 30 分钟保护 |
| emotion/relations.py | 熟悉度、许可、额度 |
| emotion/readout.py | D_t 六档短路选择 |
| emotion/display.py | template(D_t) 与 compose 装饰 |
| emotion/store.py | 原子写、schema 迁移、HMAC 假名、TTL、forget |
| emotion/engine.py | observe / render / finish / snapshot / restore / replay |
| demo.py | 30 行假宿主 |

## 已知短板

1. 词表覆盖窄：口语化夸奖（"这活儿干得漂亮"）判不出 praise；
2. engine.py 1,108 行，单类偏重；
3. 未跑真实语料回放，只验证了合成事件；
4. p 的周更公式定稿未定义，实现只提供 set_p() 与周快照。

## 数据

- 三轴 (S,W,J) 基线 (.20,.45,.45)，τ = (25,180,35) 分钟
- 满强增量：冒犯 +.14S / 感谢 +.10W / 接梗 +.12J / 道歉 −.20S +.05W / 缓和 −.10S +.04W +.08J
- 算子：plain / restrained / irony / tsundere，外显增益 g = clip(.50 + J − S, 0, 1)
