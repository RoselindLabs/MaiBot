"""配置文件结构版本常量；纯数据模块，无导入副作用。"""

# NEKO: N20 schedule-opt-in — 维护版日程开关随官方 8.16.51 模板迁移。
BOT_CONFIG_VERSION: str = "8.16.52"
CONFIG_VERSION: str = BOT_CONFIG_VERSION
# NEKO: N08 gemini-fallback — 同时迁移官方与维护版 1.17.31 分工。
MODEL_CONFIG_VERSION: str = "1.17.32"
