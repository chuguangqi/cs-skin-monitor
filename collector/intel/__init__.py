"""intel 包：涨跌分布（direction）、挂单成交概率（forecast）、涨幅雷达（radar）。

数据现实（交接文档 §3，改代码前必读）：
- 单品方向不可测（7 天准确率 64.5% < 永远猜跌 68.7%）→ 只做幅度分布
- 挂单成交是本项目唯一有真实信号的模型（AUC 0.58–0.77）
- 纯增量：不改任何已入库数据与历史信号
"""
from . import aiplan, brief, direction, forecast, radar          # noqa: F401
from . import section, section_dir, section_fc, section_radar      # noqa: F401
