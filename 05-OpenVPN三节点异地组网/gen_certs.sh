#!/usr/bin/env bash
# 三节点异地组网 —— 证书与 ovpn 生成脚本
# 用法：bash gen_certs.sh   （在 Git Bash 中运行，需在 openssl 可用环境）
set -euo pipefail
BASE="$(cd "$(dirname "$0")" && pwd)"
C="$BASE/certs"
cd "$C"

echo "[1/6] CA"
openssl req -x509 -new -nodes -newkey rsa:2048 -keyout ca.key -out ca.crt \
  -days 3650 -sha256 -config openssl.cnf -extensions v3_ca 2>/dev/null

gen_leaf() {
  local name="$1" ext="$2"
  openssl req -new -nodes -newkey rsa:2048 -keyout "${name}.key" -out "${name}.csr" \
    -subj "/CN=${name}" 2>/dev/null
  openssl x509 -req -in "${name}.csr" -CA ca.crt -CAkey ca.key -CAcreateserial \
    -out "${name}.crt" -days 3650 -sha256 -extfile openssl.cnf -extensions "$ext" 2>/dev/null
}

echo "[2/6] server"
gen_leaf server v3_server
echo "[3/6] client_IG974_B"
gen_leaf client_IG974_B v3_client
echo "[4/6] client_IG974_A (预留)"
gen_leaf client_IG974_A v3_client

echo "[5/6] dh / ta.key"
openssl dhparam -out dh.pem 2048 2>/dev/null
"/e/OpenVPN/bin/openvpn.exe" --genkey --secret ta.key 2>/dev/null || \
  openvpn --genkey --secret ta.key 2>/dev/null

echo "[6/6] 内联 ovpn"
inline_client() {
  local name="$1" out="$2"
  cat > "$out" <<EOF
client
dev tun
proto udp
remote 192.168.4.144 1194
resolv-retry infinite
nobind
persist-key
persist-tun
remote-cert-tls server
cipher AES-256-GCM
verb 3
<ca>
$(cat ca.crt)
</ca>
<cert>
$(cat ${name}.crt)
</cert>
<key>
$(cat ${name}.key)
</key>
<tls-auth>
$(cat ta.key)
</tls-auth>
key-direction 1
EOF
}
inline_client client_IG974_B "$C/client_IG974_B.ovpn"
inline_client client_IG974_A "$C/client_IG974_A.ovpn"

echo "完成。生成物在 $C"
