#!/bin/bash
# GitHub device flow，带网络错误重试（gh CLI 官方 client_id，scope 仅 repo+workflow）
CLIENT_ID="178c6fc778ccc68e1d6a"
URL="https://github.com/login/device/code"
TOKEN_URL="https://github.com/login/oauth/access_token"

post() { curl -sS --noproxy "*" -m 15 -X POST "$1" -H "Accept: application/json" -d "$2" 2>&1; }

# 第 1 步：拿 device_code（失败重试 5 次）
resp=""
for i in 1 2 3 4 5; do
  resp=$(post "$URL" "client_id=$CLIENT_ID&scope=repo,workflow")
  echo "$resp" | grep -q device_code && break
  echo "[step1 第${i}次失败，3 秒重试] $resp"
  sleep 3
done
dc=$(echo "$resp" | sed -n 's/.*"device_code":"\([^"]*\)".*/\1/p')
uc=$(echo "$resp" | sed -n 's/.*"user_code":"\([^"]*\)".*/\1/p')
if [ -z "$dc" ]; then echo "FATAL_STEP1: $resp"; exit 1; fi
echo "USER_CODE=$uc"
echo "[等待浏览器授权，最长 15 分钟，期间被重置的请求会自动重试]"

# 第 2 步：轮询 access_token，网络错误自动重试
for i in $(seq 1 150); do
  sleep 6
  r=$(post "$TOKEN_URL" "client_id=$CLIENT_ID&device_code=$dc&grant_type=urn:ietf:params:oauth:grant-type:device_code")
  if echo "$r" | grep -q "access_token"; then
    echo "TOKEN_JSON=$r"
    exit 0
  fi
  if echo "$r" | grep -q "slow_down"; then sleep 5; continue; fi
  if echo "$r" | grep -qE "expired_token|access_denied"; then echo "FATAL: $r"; exit 1; fi
  # 其余（网络错误/authorization_pending）继续轮询；每 10 轮报一次状态
  if [ $((i % 10)) -eq 0 ]; then echo "[第${i}轮仍在等待] $(echo "$r" | head -c 120)"; fi
done
echo "TIMEOUT"
