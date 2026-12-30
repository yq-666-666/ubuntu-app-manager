"""官网使用专有清单时，转换为与通用渠道相同的下载候选。"""
import json
import secrets
from urllib.parse import quote

from release_providers import _asset, _page


def _checksum(row, key, algorithm):
    value = row.get(key)
    return algorithm + ":" + value if value else ""


def vendor_assets(app, source, client):
    kind = source.kind
    if kind == "wechat":
        return _page(source, client, ("linux.weixin.qq.com", "qq.com"))
    cpu = {"amd64": "x64", "arm64": "arm64"}.get(app.arch)
    if not cpu:
        return []
    if kind == "feishu":
        data = client.json("https://www.feishu.cn/api/downloads", ("feishu.cn",))
        info = data["versions"]["Linux_deb_" + cpu]
        return [_asset(info["download_link"], ("feishucdn.com", "feishu.cn"),
                       _checksum(info, "hash", "md5"), version=info["version_number"].split("@")[-1])]
    if kind == "qq":
        data = client.json("https://qq-web.cdn-go.cn/im.qq.com_new/latest/rainbow/pcConfig.json",
                           ("qq-web.cdn-go.cn",))["Linux"]
        link = data["x64DownloadUrl" if cpu == "x64" else "armDownloadUrl"]["deb"]
        return [_asset(link, ("qqdl.gtimg.cn", "qq.com"), referer=source.url, version=data.get("version"))]
    if kind == "meeting":
        arch = "x86_64" if cpu == "x64" else "arm64"
        query = [{"package-type": "app", "channel": "0300000000", "platform": "linux",
                  "arch": arch, "decorators": ["deb"]}]
        url = ("https://meeting.tencent.com/web-service/query-download-info?q=" +
               quote(json.dumps(query, separators=(",", ":"))) + "&nonce=" + secrets.token_hex(8))
        data = client.json(url, ("meeting.tencent.com",), referer=source.url)
        return [_asset(row["url"], ("meeting.qq.com", "meeting.tencent.com"),
                       _checksum(row, "md5", "md5"), int(row["size"]), version=row.get("version"))
                for row in data["info-list"] if row["platform"] == "linux" and row["url"].endswith(".deb")]
    if kind == "workbuddy":
        data = client.json(f"https://www.workbuddy.cn/v2/update?platform=workbuddy-linux-{cpu}-deb",
                           ("workbuddy.cn",))
        return [_asset(data["url"], ("codebuddy.cn", "workbuddy.cn"),
                       _checksum(data, "sha256hash", "sha256"), version=data.get("version"))]
    if kind == "trae":
        data = client.json("https://api.trae.cn/icube/api/v1/native/version/trae/cn/latest", ("trae.cn",))
        return [_asset(row[cpu + ".deb"], ("trae.com.cn", "trae.cn"))
                for row in data["data"]["manifest"]["linux"]["download"] if row["region"] == "cn"]
    if kind == "roxy" and cpu == "x64":
        return [_asset("https://dl.roxybrowser.com/app-download/Linux-64-latest",
                       ("roxybrowser.com", "lumibrowser-hk.oss-cn-hongkong.aliyuncs.com"),
                       referer=source.url)]
    return []
