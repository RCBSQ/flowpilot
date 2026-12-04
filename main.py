import argparse
import atexit
import logging
import sys
import time
from contextlib import ExitStack

import config
import locks
import store
import summary_settings
import tracking
from archiver import ArchiveWorker
from commands import CommandWorker
from notifier import Notifier
from summary_worker import SummaryScheduler
from todos import TodoStore
from tracking import ChatManager
from wechat_reader import ReaderError, WeChatReader

FETCH_LIMIT = 300
log = logging.getLogger("wechat_assistant")


def setup_console():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(
                encoding="utf-8", errors="replace", line_buffering=True
            )
        except (AttributeError, ValueError):
            pass


def setup_logging():
    store.ensure_dirs()
    log.setLevel(logging.INFO)
    log.propagate = False
    if log.handlers:
        return
    handler = logging.FileHandler(config.LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)


def collect(reader, chat, chat_state):
    last_seq = chat_state.get("last_sort_seq")
    if last_seq is not None:
        records = reader.read_new(chat, since_seq=int(last_seq), limit=FETCH_LIMIT)
        newest = max((r["sort_seq"] for r in records), default=None)
        return records, newest

    records = reader.read_recent(chat, limit=FETCH_LIMIT)
    cutoff = time.time() - config.LOOKBACK_HOURS * 3600
    added = [r for r in records if r["ts"] >= cutoff]
    newest = max((r["sort_seq"] for r in records), default=None)
    return added, newest


def format_record(record):
    sender = record.get("sender") or record.get("sender_username") or "?"
    content = record.get("display") or record.get("content") or "[非文本]"
    return "[%s] %s / %s: %s" % (
        record.get("time", ""), record.get("chat", ""), sender, content,
    )


def run_once(reader, state):
    added_all = []
    with reader.lock():
        for chat in reader.snapshot_chats():
            chat_state = state["chats"].get(chat.username, {})
            added, newest = collect(reader, chat, chat_state)
            for record in added:
                print(format_record(record))
            store.append_messages(added)
            if newest is not None:
                state["chats"][chat.username] = {
                    "last_sort_seq": max(
                        int(chat_state.get("last_sort_seq", 0) or 0), newest
                    )
                }
            added_all.extend(added)
    store.save_state(state)
    return added_all


def cmd_doctor(reader):
    print("白名单:", ", ".join(config.WHITELIST) or "(空)", flush=True)
    reader.open()
    print("数据目录:", reader.db_dir, flush=True)
    ok = 0
    for chat in reader.chats:
        print("  会话: %s -> %s" % (chat.name, chat.username), flush=True)
        ok += 1
    for name in reader.unresolved:
        print("  未找到: %s（请检查昵称/备注/wxid 是否准确）" % name, flush=True)
    if ok == 0:
        raise ReaderError("白名单里的会话一个都没解析成功")
    print("体检通过：微信数据库可读，白名单解析 %d 个。" % ok, flush=True)


def group_usernames(reader):
    return {
        chat.username for chat in reader.snapshot_chats()
        if chat.username.endswith("@chatroom") and chat.username != "filehelper"
    }


def summary_usernames(reader):
    return {
        chat.username for chat in reader.snapshot_chats()
        if chat.username != "filehelper"
        and tracking.allowed_chat(chat.username, chat.name)
    }


def cmd_watch(reader, state):
    channel = config.INTERACTION_CHANNEL
    summary_settings.apply_persisted()
    print("开始后台服务（交互通道：%s；会话：%s），每 %d 秒轮询；"
          "摘要安静 %d 秒后触发，最短间隔 %d 分钟。"
          % (channel, ", ".join(c.name for c in reader.snapshot_chats()),
             config.POLL_SECONDS, config.SUMMARY_DEBOUNCE_SECONDS,
             config.SUMMARY_MIN_INTERVAL_MINUTES),
          flush=True)
    groups = group_usernames(reader)
    archiver = ArchiveWorker()
    archiver.set_monitored(groups)
    archiver.start()
    archiver.backlog_scan()
    archiver.set_monitored(groups)
    todo_store = TodoStore()
    chat_manager = ChatManager(reader, archiver)

    wechat_notifier = None
    qq_channel = None
    qq_notifier = None
    if channel == "qq":
        from qq_channel import QQChannel
        from qq_notifier import QQNotifier

        if not config.QQ_APPID or not config.QQ_SECRET:
            print("警告：QQ_APPID/QQ_SECRET 未配置，QQ 交互不可用。",
                  file=sys.stderr)
        qq_channel = QQChannel()
        qq_notifier = QQNotifier(qq_channel, todo_store)
        command_worker = CommandWorker(
            qq_notifier, todo_store, chat_manager,
            channel="qq",
            state_file=config.QQ_COMMAND_STATE_FILE,
            inbox_file=config.QQ_INBOX_FILE,
            ignore_outbox=True,
        )

        def on_qq(record):
            qq_notifier.handle_message(record)
            command_worker.submit([record])

        qq_channel.set_on_message(on_qq)
        qq_notifier.start()
        command_worker.start()
        qq_channel.start()
        scheduler_notifier = qq_notifier
    else:
        wechat_notifier = Notifier(todo_store)
        wechat_notifier.start()
        command_worker = CommandWorker(
            wechat_notifier, todo_store, chat_manager)
        command_worker.start()
        if not any(c.username == "filehelper" for c in reader.snapshot_chats()):
            print("警告：文件传输助手不在白名单，摘要无法发送。",
                  file=sys.stderr)
        scheduler_notifier = wechat_notifier

    scheduler = SummaryScheduler(archiver, scheduler_notifier)
    scheduler.start()
    control_server = None
    if config.CONTROL_API_ENABLED:
        try:
            from control_api import AppContext, ControlServer

            context = AppContext(
                reader=reader,
                archiver=archiver,
                todo_store=todo_store,
                chat_manager=chat_manager,
                scheduler=scheduler,
                command_worker=command_worker,
                qq_channel=qq_channel,
                qq_notifier=qq_notifier,
            )
            control_server = ControlServer(context)
            control_server.start()
        except Exception as exc:  # noqa: BLE001
            log.exception("控制 API 启动失败: %r", exc)
            print("警告：控制 API 启动失败：%s" % exc, file=sys.stderr)
    failures = 0
    try:
        while True:
            try:
                added = run_once(reader, state)
                failures = 0
                groups = group_usernames(reader)
                summary_set = summary_usernames(reader)
                archiver.set_monitored(groups)
                if added:
                    log.info("新增 %d 条消息", len(added))
                    if wechat_notifier is not None:
                        filehelper_added = [
                            r for r in added
                            if r.get("username") == "filehelper"
                        ]
                        if filehelper_added:
                            wechat_notifier.handle_messages(filehelper_added)
                            command_worker.submit(filehelper_added)
                    group_added = [
                        r for r in added if r.get("username") in groups
                    ]
                    if group_added:
                        archiver.submit(group_added)
                    summary_added = [
                        r for r in added if r.get("username") in summary_set
                    ]
                    if summary_added:
                        scheduler.notify()
            except ReaderError as exc:
                failures += 1
                log.warning("读取失败(%d): %s", failures, exc)
                print("读取失败：%s（%d 秒后重试）" % (
                    exc, config.POLL_SECONDS), file=sys.stderr)
                if failures % 3 == 0:
                    try:
                        reader.open()
                        failures = 0
                        groups = group_usernames(reader)
                        archiver.set_monitored(groups)
                        print("已重新连接微信数据库。")
                    except ReaderError as reopen_exc:
                        log.warning("重连失败: %s", reopen_exc)
            time.sleep(config.POLL_SECONDS)
    finally:
        if control_server is not None:
            control_server.stop()
            control_server.join(timeout=3)
        scheduler.stop()
        command_worker.stop()
        if wechat_notifier is not None:
            wechat_notifier.stop()
        if qq_notifier is not None:
            qq_notifier.stop()
        if qq_channel is not None:
            qq_channel.stop()
        archiver.stop()
        scheduler.join(timeout=5)
        command_worker.join(timeout=5)
        if wechat_notifier is not None:
            wechat_notifier.join(timeout=5)
        if qq_notifier is not None:
            qq_notifier.join(timeout=5)
        if qq_channel is not None:
            qq_channel.join(timeout=5)
        archiver.join(timeout=5)


def main():
    setup_console()
    setup_logging()

    parser = argparse.ArgumentParser(
        description="微信工作助手：监听 + 附件归档 + 作业/活动摘要")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--doctor", action="store_true", help="检查微信数据库与白名单")
    group.add_argument("--once", action="store_true", help="读取一轮后退出")
    group.add_argument("--watch", action="store_true", help="后台服务（默认）")
    args = parser.parse_args()

    if not args.doctor:
        stack = ExitStack()
        try:
            stack.enter_context(locks.acquire_lock(
                config.SERVICE_LOCK_FILE, stale_seconds=21600))
            atexit.register(stack.close)
        except locks.LockBusy:
            print("已有后台服务在运行，请先停止它。", file=sys.stderr, flush=True)
            sys.exit(3)

    reader = WeChatReader(config.WHITELIST, config.DB_DIR)
    try:
        if args.doctor:
            cmd_doctor(reader)
            return
        reader.open()
        state = store.load_state()
        if args.once:
            added = run_once(reader, state)
            print("本轮新增 %d 条，已写入 %s" % (len(added), config.MESSAGES_FILE))
        else:
            cmd_watch(reader, state)
    except ReaderError as exc:
        print("启动失败：%s" % exc, file=sys.stderr, flush=True)
        print("提示：请确认微信已登录并保持运行；微信刚升级过时需先重新体检。",
              file=sys.stderr, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n已停止。")


if __name__ == "__main__":
    main()
