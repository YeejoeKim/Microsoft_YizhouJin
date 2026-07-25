import os
import sys

# 【核心修复】：强制设置整个 Python 环境为 UTF-8 编码，防止控制台打印错误崩溃
os.environ["PYTHONIOENCODING"] = "utf-8"
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

from google import genai
from dotenv import load_dotenv

load_dotenv()
api_key = os.getenv("GEMINI_API_KEY")

# 初始化
client = genai.Client(api_key=api_key)

try:
    print("正在获取模型列表，请稍候...")
    models = client.models.list()
    # 这里我们只打印模型名字，不打印复杂对象，防止再次触发编码问题
    for m in models:
        print(f"找到可用模型: {m.name}")
except Exception as e:
    # 强制将错误信息转换为安全编码，绝对不会触发崩溃
    print("获取失败，报错详细信息如下：")
    print(str(e).encode('ascii', 'ignore').decode('ascii'))