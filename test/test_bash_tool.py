"""Bash 工具测试"""

from pathlib import Path


class TestBashTool:
    """Bash 工具测试"""

    def test_bash_basic_command(self, tools):
        """测试 bash 工具 - 基本命令"""
        from core.tools import get_tool_by_name

        bash_tool = get_tool_by_name(tools, "bash")
        result = bash_tool.execute(command="echo 'test'")
        assert not result.error
        assert not result.meta.get("truncated")
        assert "test" in result.output

    def test_bash_directory_listing(self, tools, test_workspace):
        """测试 bash 工具 - 目录列表"""
        from core.tools import get_tool_by_name

        # 先创建一些文件
        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="ls_test.txt", content="test")

        bash_tool = get_tool_by_name(tools, "bash")
        result = bash_tool.execute(command="ls -la")
        assert not result.error
        assert "ls_test.txt" in result.output

    def test_bash_python_execution(self, tools):
        """测试 bash 工具 - Python 执行"""
        from core.tools import get_tool_by_name

        bash_tool = get_tool_by_name(tools, "bash")
        result = bash_tool.execute(command="python3 --version")
        # 某些环境可能没有 python3，尝试 python
        if result.error:
            result = bash_tool.execute(command="python --version")
        # 应该能找到 Python
        assert "Python" in result.output or "python" in result.output.lower()

    def test_bash_working_directory(self, tools, test_workspace):
        """测试 bash 工具 - 工作目录"""
        from core.tools import get_tool_by_name

        bash_tool = get_tool_by_name(tools, "bash")
        result = bash_tool.execute(command="pwd")
        assert not result.error
        # 应该包含测试工作目录的路径
        assert test_workspace.replace("\\", "/") in result.output or \
               Path(test_workspace).name in result.output

    def test_long_output_keeps_tail(self, tools):
        """长输出保留尾部（错误/退出信息通常在末尾）。"""
        from core.tools import get_tool_by_name

        bash_tool = get_tool_by_name(tools, "bash")
        result = bash_tool.execute(command="seq 1 30000")
        assert not result.error
        assert result.meta.get("truncated") is True
        assert "showing tail" in result.output
        assert "30000" in result.output

    def test_long_output_reports_full_path(self, tools, tmp_path):
        """长输出截断时给出完整输出文件路径。"""
        from core.tools import get_tool_by_name

        bash_tool = get_tool_by_name(tools, "bash")
        output_file = tmp_path / "full.txt"
        bash_tool.output_file = str(output_file)
        result = bash_tool.execute(command="seq 1 30000")
        bash_tool.output_file = None
        assert not result.error
        assert "full output:" in result.output
        assert output_file.exists()
        assert "30000" in output_file.read_text(encoding="utf-8")


class TestBashOutputStreaming:
    """stdout 读取改为分块后，输出内容与实时性必须与逐字符读取一致。

    回归背景：reader 从文本层 read(1) 改为底层 buffer.read1(8192) 后，
    绕过了文本层的 universal newlines 转换，需自行把 CRLF/孤立 CR 归一为 LF。
    """

    def _bash(self, tools):
        from core.tools import get_tool_by_name
        return get_tool_by_name(tools, "bash")

    def test_crlf_normalized_to_lf(self, tools):
        result = self._bash(tools).execute(command="printf 'a\r\nb\r\nc\r\n'")
        assert not result.error
        assert result.output.strip() == "a\nb\nc"
        assert "\r" not in result.output

    def test_lone_cr_normalized(self, tools):
        result = self._bash(tools).execute(command="printf 'x\ry\r'")
        assert not result.error
        assert "\r" not in result.output

    def test_large_output_not_lost_across_chunks(self, tools):
        """大输出跨多个读取块时不得丢内容（按流式回调统计行数，绕开工具截断）。"""
        tool = self._bash(tools)
        received: list[str] = []
        tool.on_output = lambda text, written: received.append(text)
        try:
            result = tool.execute(command="seq 1 20000", timeout=60)
        finally:
            tool.on_output = None
        assert not result.error
        assert "".join(received).count("\n") == 20000

    def test_streaming_callback_receives_output(self, tools):
        """on_output 回调仍能收到增量输出（实时流式不退化）。"""
        tool = self._bash(tools)
        chunks: list[str] = []
        tool.on_output = lambda text, written: chunks.append(text)
        try:
            result = tool.execute(command="echo streamed-line")
        finally:
            tool.on_output = None
        assert not result.error
        assert "streamed-line" in "".join(chunks)


def test_background_tasks_scoped_by_owner_session():
    """后台任务注册表是进程级单例：按会话过滤后不能再看到他人任务。"""
    from core.tools.background import BackgroundTask, BackgroundTaskManager

    saved = dict(BackgroundTaskManager._tasks)
    BackgroundTaskManager._tasks.clear()
    try:
        BackgroundTaskManager.register(BackgroundTask(task_id="bg-a", command="a", session_id="s1"))
        BackgroundTaskManager.register(BackgroundTask(task_id="bg-b", command="b", session_id="s2"))
        assert [t["task_id"] for t in BackgroundTaskManager.list_tasks(session_id="s1")] == ["bg-a"]
        assert {t["task_id"] for t in BackgroundTaskManager.list_tasks()} == {"bg-a", "bg-b"}
    finally:
        BackgroundTaskManager._tasks.clear()
        BackgroundTaskManager._tasks.update(saved)


def test_background_list_labels_task_kinds(tools):
    """后台任务在共享列表里按 kind 标注（shell / agent）。"""
    from unittest.mock import MagicMock

    from core.tools import get_tool_by_name
    from core.tools.background import BackgroundTask, BackgroundTaskManager

    saved = dict(BackgroundTaskManager._tasks)
    BackgroundTaskManager._tasks.clear()
    try:
        for tid, kind in (("bg-sh", "shell"), ("bg-ag", "agent")):
            proc = MagicMock()
            proc.poll.return_value = None
            task = BackgroundTask(task_id=tid, command=f"echo {tid}", kind=kind, process=proc)
            if kind == "agent":
                task.result = {"status": "running"}
                task.command = "agent task"
            BackgroundTaskManager.register(task)
        result = get_tool_by_name(tools, "bash")._list_background_tasks()
        assert "[shell]" in result.output
        assert "[agent]" in result.output
    finally:
        BackgroundTaskManager._tasks.clear()
        BackgroundTaskManager._tasks.update(saved)


def test_killed_background_task_reports_terminated(tools):
    """kill 后的 read 回执必须是 terminated，而不是 completed。"""
    from unittest.mock import MagicMock

    from core.tools import get_tool_by_name
    from core.tools.background import BackgroundTask, BackgroundTaskManager

    proc = MagicMock()
    proc.poll.return_value = 1
    proc.returncode = 1
    task = BackgroundTask(task_id="bg-killed-test", command="x", kind="shell",
                          process=proc, status="killed")
    task.output_queue.put("partial line\n")
    task.output_queue.put(None)
    BackgroundTaskManager.register(task)
    try:
        result = get_tool_by_name(tools, "bash")._read_background_task("bg-killed-test")
    finally:
        BackgroundTaskManager.remove("bg-killed-test")

    assert not result.error
    assert "terminated" in result.output
    assert "completed" not in result.output
    assert "exit code 1" in result.output
    assert task.status == "killed"


def test_background_reader_emits_captured_context_output_callback(tools):
    """新执行路径下 on_output 在 ToolCallContext 中：后台 reader 线程必须沿用
    启动时捕获的回调，不能回退读取实例属性（跨线程无 contextvar）。"""
    import time

    from core.tools import get_tool_by_name
    from core.tools.background import BackgroundTaskManager
    from core.tools.call_context import (
        ToolCallContext,
        reset_current_tool_call,
        set_current_tool_call,
    )

    tool = get_tool_by_name(tools, "bash")
    chunks: list[str] = []
    orig_runtime = getattr(tool, "approval_runtime", None)
    tool.approval_runtime = object()  # 新流程路径要求工具绑定 runtime（本用例只测输出隔离）
    ctx = ToolCallContext(
        tool_name="bash",
        tool_use_id="tu-bg-stream",
        on_output=lambda text, written: chunks.append(text),
    )
    saved = dict(BackgroundTaskManager._tasks)
    token = set_current_tool_call(ctx)
    try:
        result = tool.execute(command="echo bg-stream-line", run_in_background=True)
        assert not result.error
        task_id = ""
        for line in result.output.splitlines():
            if line.startswith("Task ID:"):
                task_id = line.split(":", 1)[1].strip()
        assert task_id
        deadline = time.time() + 10
        while time.time() < deadline and "bg-stream-line" not in "".join(chunks):
            time.sleep(0.05)
        assert "bg-stream-line" in "".join(chunks)
    finally:
        reset_current_tool_call(token)
        tool.approval_runtime = orig_runtime
        BackgroundTaskManager._tasks.clear()
        BackgroundTaskManager._tasks.update(saved)
