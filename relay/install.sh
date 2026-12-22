#!/usr/bin/env bash
# SyncBridge 私有中转和加密存储（Linux，需 root、systemd 和 Python 3）
#
# 用法：
#   sudo bash install.sh                 # 端口 22067，口令随机生成
#   sudo PORT=443 bash install.sh        # 换端口
#   sudo TOKEN=自己定的口令 bash install.sh
#   sudo bash install.sh mobile          # 只装（或更新）手机中转，别的不动
#   sudo bash install.sh uninstall       # 卸载
#
# 装的是 Syncthing 官方的中转程序 strelaysrv（开源）。它只负责把两台电脑的
# 加密数据原样转手，看不到内容；设了口令后，不知道口令的人用不了你的中转。
# 本脚本让它「不加入公共中转池」，只给你自己用。
set -euo pipefail

VERSION="v2.2.0"
NAME="syncbridge-relay"
DIR="/var/lib/${NAME}"
BIN="/usr/local/bin/strelaysrv"
UNIT="/etc/systemd/system/${NAME}.service"
CLOUD=syncbridge-cloud
HOME_DIR="/var/lib/${CLOUD}"
ENGINE="/usr/local/bin/syncbridge-syncthing"
CLI="/usr/local/bin/${CLOUD}"
CLOUD_UNIT="/etc/systemd/system/${CLOUD}.service"

if [ "$(id -u)" -ne 0 ]; then echo "请用 root 运行：sudo bash $0" >&2; exit 1; fi

# 手机中转：手机上的同桥经它连到电脑。它只转交密文（手机和电脑之间另有端到端加密），只听本机，
# 要你自己用 nginx 之类把一个 https 地址转给它。口令由上面中转的口令派生，电脑端按同一算法算，不用另外填。
MOBILE=syncbridge-mobile
MOBILE_UNIT="/etc/systemd/system/${MOBILE}.service"
MOBILE_BIN="/usr/local/lib/syncbridge/mobile_relay.py"
MOBILE_ENV="${DIR}/mobile.env"
MOBILE_PORT="${MOBILE_PORT:-8843}"

install_mobile() {
  local src
  src="$(dirname "$(readlink -f "$0")")/mobile_relay.py"
  [ -f "${src}" ] || { echo "没找到 ${src}：把仓库里的 relay/mobile_relay.py 和本脚本放在同一个目录再运行" >&2; return 1; }
  [ -f "${DIR}/token" ] || { echo "还没装中转，先运行：sudo bash $0" >&2; return 1; }
  command -v python3 >/dev/null || { echo "需要 python3" >&2; return 1; }
  [[ "${MOBILE_PORT}" =~ ^[1-9][0-9]{0,4}$ ]] || { echo "手机中转端口无效" >&2; return 1; }
  install -D -m 0644 "${src}" "${MOBILE_BIN}"
  ( umask 077
    printf 'SB_MOBILE_HOST_TOKEN=%s\nSB_MOBILE_PORT=%s\n' \
      "$(printf 'sb-mobile-host:%s' "$(cat "${DIR}/token")" | sha256sum | cut -d' ' -f1)" "${MOBILE_PORT}" > "${MOBILE_ENV}" )
  chown root:root "${MOBILE_ENV}"; chmod 0600 "${MOBILE_ENV}"
  cat > "${MOBILE_UNIT}" <<EOF
[Unit]
Description=SyncBridge mobile relay
After=network-online.target
Wants=network-online.target

[Service]
User=${NAME}
Group=${NAME}
EnvironmentFile=${MOBILE_ENV}
ExecStart=$(command -v python3) ${MOBILE_BIN}
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
MemoryMax=300M

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "${MOBILE}" >/dev/null 2>&1
  systemctl restart "${MOBILE}"
  sleep 2
  if ! systemctl is-active --quiet "${MOBILE}"; then
    echo "手机中转没有起来，日志如下：" >&2; journalctl -u "${MOBILE}" -n 30 --no-pager >&2; return 1
  fi
  echo
  echo "================ 手机中转已就绪 ================"
  echo "它只听本机 127.0.0.1:${MOBILE_PORT}。手机只认 https，所以还要在这台服务器的 nginx（要有域名和证书）里加一段："
  cat <<EOF

    location /sbm/ {
        proxy_pass http://127.0.0.1:${MOBILE_PORT}/;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_read_timeout 75s;
        proxy_buffering off;
        proxy_request_buffering off;
        client_max_body_size 3m;
        access_log off;
    }

EOF
  echo "然后 nginx -t && systemctl reload nginx。电脑上的同桥里，「设置 → 手机」的中转地址填 https://你的域名/sbm"
}

if [ "${1:-}" = "mobile" ]; then install_mobile; exit; fi

if [ "${1:-}" = "uninstall" ]; then
  systemctl disable --now "${NAME}" 2>/dev/null || true
  systemctl disable --now "${CLOUD}" 2>/dev/null || true
  systemctl disable --now "${MOBILE}" 2>/dev/null || true
  rm -f "${UNIT}" "${BIN}" "${CLOUD_UNIT}" "${ENGINE}" "${CLI}" "${MOBILE_UNIT}" "${MOBILE_BIN}" "${MOBILE_ENV}"
  systemctl daemon-reload
  echo "已卸载。保留中转密钥 ${DIR} 和云端密钥、加密文件 ${HOME_DIR}。"
  exit 0
fi

# 四个摘要取自 Syncthing v2.2.0 的 sha256sum.txt.asc，已用指纹 FBA2E162F2F44657B38F0309E5665F9BD5970C47 的公钥验签。升级 VERSION 时须用该公钥验证新版 sha256sum.txt.asc，从验签通过的内容中取出并同时更新四个摘要及下方版本号。
if [ "${VERSION}" != "v2.2.0" ]; then
  echo "没有 ${VERSION} 对应的安装包校验值，停止安装" >&2
  exit 1
fi
case "$(uname -m)" in
  x86_64|amd64)
    ARCH="amd64"
    SUM="8d881c2a3ea37d7b3c3fc2d3bdcfa469ba5b470fd12185233ff34f4fe1b2fe47"
    CLOUD_SUM="7482a95771c7ac7adf1b59dd1c471ca11ab54387c35557a209d09a7b363dcda4"
    ;;
  aarch64|arm64)
    ARCH="arm64"
    SUM="25dc73480c2be7e7eb9d2720ee54a963c9c026402ce0782f113557cbc5ad2039"
    CLOUD_SUM="b318c3e4952685cc339587a5039a704e5f6c74fe39dd734b5623306f83ae4a36"
    ;;
  *) echo "暂不支持的处理器架构：$(uname -m)" >&2; exit 1 ;;
esac
command -v systemctl >/dev/null || { echo "这台机器没有 systemd，本脚本不适用" >&2; exit 1; }
command -v curl >/dev/null || { echo "需要 curl，请先安装" >&2; exit 1; }
command -v sha256sum >/dev/null || { echo "需要 sha256sum，请先安装 coreutils" >&2; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "${TMP}"' EXIT
command -v python3 >/dev/null && command -v runuser >/dev/null || { echo "需要 python3 和 runuser" >&2; exit 1; }
OLD_PORT=""
if [ -f "${UNIT}" ]; then
  OLD_PORT="$(sed -nE 's/^ExecStart=.* -listen=:([0-9]+) .*/\1/p' "${UNIT}")"
  [ -n "${OLD_PORT}" ] || { echo "无法识别已有中转端口，已保留原配置并停止安装" >&2; exit 1; }
fi
PORT="${PORT:-${OLD_PORT:-22067}}"
[[ "${PORT}" =~ ^[1-9][0-9]{0,4}$ ]] && (( PORT <= 65535 && PORT != 22000 && PORT != 18384 )) ||
  { echo "中转端口无效或与云端端口冲突" >&2; exit 1; }

verify_cloud() {
  printf '%s  %s\n' "${CLOUD_SUM}" "$1" | sha256sum -c -
}
BASE="https://github.com/syncthing/syncthing/releases/download/${VERSION}"
DIST="syncthing-linux-${ARCH}-${VERSION}"
(
  cd "${TMP}"
  curl --proto '=https' -fL --retry 3 -o "${DIST}.tar.gz" "${BASE}/${DIST}.tar.gz"
  verify_cloud "${DIST}.tar.gz" || { echo "云端程序校验失败，停止安装" >&2; exit 1; }
  tar -xzf "${DIST}.tar.gz" "${DIST}/syncthing"
)

if [ -x "${BIN}" ] && [ -f "${UNIT}" ] && [ -f "${DIR}/token" ] && [ "${OLD_PORT}" = "${PORT}" ] && [ -z "${TOKEN:-}" ]; then
  TOKEN="$(cat "${DIR}/token")"
  systemctl enable --now "${NAME}"
else
URL="https://github.com/syncthing/relaysrv/releases/download/${VERSION}/strelaysrv-linux-${ARCH}-${VERSION}.tar.gz"
echo "下载 ${URL}"
curl -fL --retry 3 -o "${TMP}/relay.tar.gz" "${URL}"
echo "${SUM}  ${TMP}/relay.tar.gz" | sha256sum -c - >/dev/null || { echo "下载的文件校验不通过，已放弃安装" >&2; exit 1; }
tar -xzf "${TMP}/relay.tar.gz" -C "${TMP}"
install -m 0755 "$(find "${TMP}" -type f -name strelaysrv | head -n1)" "${BIN}"

id -u "${NAME}" >/dev/null 2>&1 || useradd --system --user-group --home-dir "${DIR}" --shell /usr/sbin/nologin "${NAME}"
install -d -o "${NAME}" -g "${NAME}" -m 0700 "${DIR}"

# 口令：沿用上次的；没有就随机生成一个
if [ -z "${TOKEN:-}" ] && [ -f "${DIR}/token" ]; then TOKEN="$(cat "${DIR}/token")"; fi
if [ -z "${TOKEN:-}" ]; then TOKEN="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"; fi
case "${TOKEN}" in *[!A-Za-z0-9._-]*) echo "口令只能用字母、数字和 . _ -" >&2; exit 1 ;; esac
printf '%s' "${TOKEN}" > "${DIR}/token"; chown "${NAME}:${NAME}" "${DIR}/token"; chmod 0600 "${DIR}/token"

CAP=""
if [ "${PORT}" -lt 1024 ]; then CAP="AmbientCapabilities=CAP_NET_BIND_SERVICE"; fi
cat > "${UNIT}" <<EOF
[Unit]
Description=SyncBridge relay (Syncthing strelaysrv ${VERSION})
After=network-online.target
Wants=network-online.target

[Service]
User=${NAME}
Group=${NAME}
ExecStart=${BIN} -listen=:${PORT} -keys=${DIR} -pools= -status-srv= -token=${TOKEN}
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=${DIR}
PrivateTmp=true
${CAP}

[Install]
WantedBy=multi-user.target
EOF
chmod 0600 "${UNIT}"   # 文件里有口令，只让 root 看
systemctl daemon-reload
systemctl enable "${NAME}" >/dev/null 2>&1
systemctl restart "${NAME}"
fi
sleep 3
if ! systemctl is-active --quiet "${NAME}"; then
  echo "服务没有起来，日志如下：" >&2; journalctl -u "${NAME}" -n 30 --no-pager >&2; exit 1
fi
RID="$(journalctl -u "${NAME}" -n 60 --no-pager 2>/dev/null | grep -o 'id=[A-Z0-9-]\{50,\}' | tail -n1 | cut -d= -f2 || true)"

echo
echo "================ 中转服务器已就绪 ================"
echo "在 SyncBridge 界面的「中转服务器」里填："
echo "  地址        这台服务器的公网 IP 或域名"
echo "  端口        ${PORT}"
echo "  口令        ${TOKEN}"
[ -n "${RID}" ] && echo "  服务器编号  ${RID}   （选填，填了能防别人冒充这台服务器）"
echo
echo "还要做一件事：在云厂商的安全组 / 防火墙里放行 TCP ${PORT} 入站。"
echo "查看状态：systemctl status ${NAME}    查看日志：journalctl -u ${NAME} -f"

id -u "${CLOUD}" >/dev/null 2>&1 || useradd --system --user-group --home-dir "${HOME_DIR}" --shell /usr/sbin/nologin "${CLOUD}"
install -d -m 0700 -o "${CLOUD}" -g "${CLOUD}" "${HOME_DIR}" "${HOME_DIR}/data"
if [ -f "${CLOUD_UNIT}" ]; then systemctl stop "${CLOUD}"; fi
install -m 0755 "${TMP}/${DIST}/syncthing" "${ENGINE}"
if [ ! -f "${HOME_DIR}/config.xml" ]; then
  # 管理页面用独立随机密码，丢弃原文。命令行只读本机配置里的随机 API 密钥。
  python3 -c 'import secrets; print(secrets.token_hex(24))' |
    runuser -u "${CLOUD}" -- "${ENGINE}" generate --home="${HOME_DIR}" --no-port-probing --gui-user=cloud --gui-password=-
fi

# 第一次启动前就限制网络和自动接收方式。重装时保留已登记的设备、文件夹和密钥。
runuser -u "${CLOUD}" -- python3 - "${HOME_DIR}" <<'CLOUD_CONFIG'
import secrets
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def configure(root, data):
    def set_text(node, key, value):
        el = node.find(key)
        if el is None:
            el = ET.SubElement(node, key)
        el.text = value

    gui = root.find("gui")
    gui.set("enabled", "true")
    gui.set("tls", "false")
    set_text(gui, "address", "127.0.0.1:18384")
    if not gui.findtext("user") or not gui.findtext("password"):
        raise SystemExit("缺少管理页面口令，停止安装")
    if not gui.findtext("apikey"):
        set_text(gui, "apikey", secrets.token_hex(32))
    opts = root.find("options")
    for el in opts.findall("listenAddress"):
        opts.remove(el)
    set_text(opts, "listenAddress", "tcp://0.0.0.0:22000")
    for key in ("globalAnnounceEnabled", "localAnnounceEnabled", "natEnabled",
                "relaysEnabled", "crashReportingEnabled", "startBrowser"):
        set_text(opts, key, "false")
    set_text(opts, "urAccepted", "-1")
    set_text(opts, "autoUpgradeIntervalH", "0")
    folder = root.find("defaults/folder")
    folder.set("path", str(data))
    folder.set("type", "receiveencrypted")
    for f in root.findall("folder"):
        if f.get("type") != "receiveencrypted":
            raise SystemExit("检测到未加密文件夹，停止安装")


if __name__ == "__main__":
    home = Path(sys.argv[1])
    tree = ET.parse(home / "config.xml")
    configure(tree.getroot(), home / "data")
    tmp = home / "config.xml.tmp"
    tree.write(tmp, encoding="utf-8", xml_declaration=True)
    tmp.chmod(0o600)
    tmp.replace(home / "config.xml")
CLOUD_CONFIG

cat > "${CLOUD_UNIT}" <<EOF
[Unit]
Description=SyncBridge encrypted storage (Syncthing ${VERSION})
After=network-online.target
Wants=network-online.target

[Service]
User=${CLOUD}
Group=${CLOUD}
WorkingDirectory=${HOME_DIR}
Environment=STNODEFAULTFOLDER=1
ExecStart=${ENGINE} serve --home=${HOME_DIR} --no-browser --no-restart --no-upgrade --no-port-probing
Restart=always
RestartSec=5
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=${HOME_DIR}
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

cat > "${TMP}/cloud-cli" <<'CLOUD_CLI'
#!/usr/bin/python3
import http.client
import json
import sys
import urllib.parse
import xml.etree.ElementTree as ET


def local_api(key, port=18384):
    # 固定回环，不使用代理，也不跟随重定向。
    def request(path, method="GET", data=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            body = json.dumps(data).encode() if data is not None else None
            conn.request(method, path, body, {"X-API-Key": key, "Content-Type": "application/json"})
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raise SystemExit("云端接口请求失败，HTTP %d" % response.status)
            return json.loads(response.read() or b"null")
        finally:
            conn.close()
    return request


def main(args, api):
    me = api("/rest/system/status")["myID"]
    if args == ["id"]:
        print(me)
        return
    if args == ["list"]:
        connections = api("/rest/system/connections")["connections"]
        print("已登记的电脑")
        for dev in api("/rest/config/devices"):
            key = dev["deviceID"]
            if key != me:
                online = connections.get(key, {}).get("connected")
                print(key, dev["name"], "在线" if online else "离线")
        print("服务器上的文件夹")
        for folder in api("/rest/config/folders"):
            query = urllib.parse.urlencode({"folder": folder["id"]})
            status = api("/rest/db/status?" + query)
            progress = api("/rest/db/completion?" + query)
            print(folder["id"], status["state"], "%.1f%%" % progress["completion"],
                  "还差", progress["needItems"], "项", progress["needBytes"], "字节",
                  "待删除", progress["needDeletes"], "项")
        return
    if not ((len(args) == 3 and args[0] == "add") or (len(args) == 2 and args[0] == "remove")):
        raise SystemExit("用法：syncbridge-cloud id | list | add <设备编号> <名字> | remove <设备编号>")
    key = api("/rest/svc/deviceid?" + urllib.parse.urlencode({"id": args[1]})).get("id")
    if not key or key == me:
        raise SystemExit("请填有效的电脑设备编号")
    path = "/rest/config/devices/" + key
    if args[0] == "add":
        api(path, "PUT", {"deviceID": key, "name": args[2], "addresses": ["dynamic"],
                          "autoAcceptFolders": True, "introducer": False})
        print("已登记", key)
    else:
        api(path, "DELETE")
        print("已移除", key)


if __name__ == "__main__":
    try:
        key = ET.parse("/var/lib/syncbridge-cloud/config.xml").findtext("gui/apikey")
        main(sys.argv[1:], local_api(key))
    except (OSError, ValueError, ET.ParseError, http.client.HTTPException) as exc:
        raise SystemExit("请用 sudo 运行并检查 syncbridge-cloud 服务：" + str(exc))
CLOUD_CLI
install -m 0755 "${TMP}/cloud-cli" "${CLI}"
systemctl daemon-reload
systemctl enable --now "${CLOUD}"
for attempt in {1..30}; do
  if CID="$("${CLI}" id 2>/dev/null)"; then break; fi
  sleep 1
done
[ -n "${CID}" ] || { echo "云端服务未就绪，请查看 journalctl -u ${CLOUD}" >&2; exit 1; }

echo
echo "================ 云端存储已就绪 ================"
echo "云端设备编号  ${CID}"
echo "请在云服务器安全组和防火墙放行 22000/tcp（云端）和 ${PORT}/tcp（中转）。"
echo "两台电脑分别在「云端存储」复制登记命令，在服务器上执行。"
echo "两台都填这台服务器的公网 IP 或域名、上面的云端设备编号和同一个云端密码。密码只在电脑上填。"
echo "查看登记和进度：sudo syncbridge-cloud list"

# 手机中转是可选的：脚本旁边有 mobile_relay.py 就一起装上
if [ -f "$(dirname "$(readlink -f "$0")")/mobile_relay.py" ]; then install_mobile || echo "手机中转没装成，其余不受影响。" >&2; fi
