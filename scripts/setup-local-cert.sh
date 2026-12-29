#!/bin/bash
# 一键在当前用户的登录钥匙串创建免费的本机代码签名证书（$0 永不掉 macOS 辅助功能/屏幕录制权限）
# 兼容 macOS 自带 LibreSSL 与 Homebrew OpenSSL，零第三方依赖；临时私钥文件在退出时自动销毁。
set -euo pipefail

CERT_NAME="${1:-Local Code Signing}"
KEYCHAIN="$HOME/Library/Keychains/login.keychain-db"

# 若本机已有可用的同名代码签名证书，直接复用
if security find-identity -v -p codesigning "$KEYCHAIN" 2>/dev/null | grep -Fq "\"$CERT_NAME\""; then
  echo "✓ 本机钥匙串已存在可用代码签名证书：$CERT_NAME"
  security find-identity -v -p codesigning "$KEYCHAIN"
  exit 0
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
chmod 700 "$TMP"

cat > "$TMP/cert.cnf" <<EOF
[ req ]
default_bits       = 2048
distinguished_name = req_dn
x509_extensions    = v3_codesign
prompt             = no

[ req_dn ]
CN = $CERT_NAME

[ v3_codesign ]
basicConstraints = critical, CA:false
keyUsage         = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
EOF

PASS="$(uuidgen)"

echo "1/3 生成 10 年期本机自签名代码证书：$CERT_NAME ..."
openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout "$TMP/key.pem" \
  -out "$TMP/cert.pem" \
  -days 3650 \
  -config "$TMP/cert.cnf" 2>/dev/null

openssl pkcs12 -export \
  -inkey "$TMP/key.pem" \
  -in "$TMP/cert.pem" \
  -out "$TMP/cert.p12" \
  -passout "pass:$PASS" 2>/dev/null

echo "2/3 导入登录钥匙串并授权 /usr/bin/codesign 免弹窗使用..."
security import "$TMP/cert.p12" -k "$KEYCHAIN" -P "$PASS" -T /usr/bin/codesign >/dev/null

echo "3/3 写入代码签名信任（macOS 将弹出一次 Touch ID / 登录密码确认）..."
security add-trusted-cert -p codeSign -k "$KEYCHAIN" "$TMP/cert.pem"

echo ""
echo "✓ 已完成配置，当前本机可用代码签名证书："
security find-identity -v -p codesigning "$KEYCHAIN"
echo ""
echo "接下来运行 bash install.sh 即可自动使用「$CERT_NAME」签名，之后无论重编译多少次都不会再掉系统权限。"
