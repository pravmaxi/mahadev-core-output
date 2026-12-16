
import urllib.request
import json

try:
    url = "https://api.ipify.org?format=json"

    with urllib.request.urlopen(url, timeout=10) as response:
        data = json.loads(response.read().decode())

    print("VS Code Terminal Public IP:", data["ip"])

except Exception as e:
    print("IP check failed:", e)
