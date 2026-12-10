"""运行时提供者：把行为按关注点拆出内核。

设计见 ``workspaces/default/docs/design/kernel-hooks-design.md`` §五。
每个提供者通过 ``register(bus)`` 向 ``core.kernel.HookBus`` 注册监听器。
"""
