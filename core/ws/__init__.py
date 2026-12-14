"""工作区子包 core.ws（D1 建包时从 core/ 根目录迁入）。

包名取 ``ws`` 而非 ``workspace``：升级包覆盖按顶层目录名排除用户数据目录
（data / workspace / workspaces），旧包名 core/workspace 曾因此被整体跳过，
升级后启动报 ModuleNotFoundError。
"""
