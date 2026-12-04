import getpass
import sys
from pathlib import Path

from dotenv import load_dotenv  # noqa: F401  (ensures venv is the intended one)

ENV_PATH = Path(__file__).resolve().with_name(".env")
VAR = "DEEPSEEK_API_KEY="


def main():
    key = getpass.getpass("粘贴 DeepSeek API key（输入不会显示）: ").strip()
    if len(key) < 10:
        print("key 太短，未修改。")
        return 1
    if not ENV_PATH.exists():
        print("找不到 %s" % ENV_PATH)
        return 1
    text = ENV_PATH.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    replaced = False
    for index, line in enumerate(lines):
        if line.strip().startswith(VAR):
            lines[index] = VAR + key
            replaced = True
            break
    if not replaced:
        lines.append(VAR + key)
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("已写入 %s（key 未回显）。" % ENV_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
