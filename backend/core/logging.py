"""统一配置日志格式、级别并提供模块日志记录器。"""

import logging


# 按指定级别设置统一日志格式与输出配置。
def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


# 按模块名称返回日志记录器，便于按来源定位日志。
def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
