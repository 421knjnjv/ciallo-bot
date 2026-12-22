"""Trusted host-side turn scope; never supplied by model tool arguments."""
from contextvars import ContextVar

conversation = ContextVar('conversation', default=None)
# 可信操作主体：只有由宿主入口（主人私聊、无外部引用素材）显式设置，
# 模型/工具参数无法伪造；高权限工具据此独立鉴权。
actor = ContextVar('actor', default=None)
# 本轮是否已引入外部/引用资料：一旦为 True，高权限动作权限在本轮关闭，
# 与资料来源解耦，外部内容无法借本轮可信主体调用高权限工具。
external = ContextVar('external', default=False)
# 宿主控制的模型工具执行上下文标记：模型工具调用期间为 True。
model_tools = ContextVar('model_tools', default=False)
