"""Web 接入端的能力档案。

渲染面事实来自 ``web/static/utils.js`` 的 ``renderMarkdown``：marked + DOMPurify
（放行 MathJax 标签与 iframe）、mermaid 代码块渲染为 SVG、相对路径图片改写为
``/api/workspaces/{uuid}/files/...``、PDF 转 iframe 预览。

注册时机：``web/web_api.py`` 的 lifespan 内 import 本模块。
"""

from core.interface_profile import InterfaceProfile, register_profile
from core.outbox import register_outbox_handler
from web.delivery import drain_web_files

PROFILE = InterfaceProfile(
    name="web",
    label="Web UI (browser client)",
    renders=(
        "markdown",
        "tables",
        "LaTeX",
        "mermaid",
        "inline SVG",
        "images by workspace-relative path",
        "PDF preview",
    ),
    max_message_chars=None,
    streaming=True,
    thinking_visible=True,
    # send_user_file 在 Web 落地为下载卡片：回合末 drain outbox → EventBus file
    # 事件 + 落一条 file_card 消息（见 core/default_sink.py）
    can_send_file=True,
    file_delivery="link",
    pending_style="cards",
    pending_push=True,
    # file_size_limit_mb 不设：交付是本地下载链接（FileResponse 流式响应），
    # 不经过富媒体上传，多大都行
    guidance=(
        # 交付判据：生成了用户该看到的产物后必须二选一——内联引用或调工具。
        # 只写文字描述不算交付（2026-10-19 回归：画完花只写了描述，浏览器什么都没有）。
        "When you produce an image or file the user should see, deliver it — inline it "
        "by workspace-relative path (e.g. `![plot](plot.svg)`), or call `send_user_file`. "
        "Describing it without doing either is not delivery.",
        "Never use `file://` URLs or absolute paths.",
        "Do NOT rasterize a diagram to PNG for display — SVG and mermaid render "
        "natively.",
        "Write large artifacts (HTML/SVG/reports) to the workspace and reference "
        "them by path; never inline more than ~4KB of markup in a reply.",
    ),
)

register_profile(PROFILE)

# 出站文件交付处理器：core.default_sink 在回合末按注册表取用，core 不反向 import web。
register_outbox_handler("web", drain_web_files)
