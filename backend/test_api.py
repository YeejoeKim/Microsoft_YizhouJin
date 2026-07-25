import os
from google import genai
from dotenv import load_dotenv


load_dotenv()

# 2. 使用新版 SDK 初始化 (这是最正确的姿势)
client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

try:
    print("正在连接 Gemini (新版 SDK)...")
    response = client.models.generate_content(
        model="gemini-1.5-flash",
        contents="你好，请回复'测试成功'"
    )
    print("API 调用成功！返回结果:")
    print(response.text)
except Exception as e:
    print("API 调用失败，详细错误如下:")
    print(e)