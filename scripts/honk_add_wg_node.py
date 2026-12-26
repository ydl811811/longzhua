#!/usr/bin/env python3
"""在 honk.db 的当前 head revision 上加 WireGuard 节点 + IPv6WG 组，生成新 revision。

走 skill §2.1「直写 revision 表」路线：不重建库、不碰 admin 记录（面板密码不受影响）。
只改 node 段和 group 段，不动 dns/routing（第二、三步由老大单独拍板）。

用法: add_wg_node.py <db文件前缀> [--dry-run]
"""
import hashlib
import json
import sqlite3
import sys

WG_LINK = (
    "wireguard://yMr%2BIP5TE973p1oHIhb8dIFK9Uvq%2B1%2B3M4QFmFat7Ug%3D"
    "@169.128.221.9:21607"
    "?publickey=Ef68IDptptURzj7vMo8jAJcNFBBQtCm25q6BScwwclE%3D"
    "&address=2a11%3A6c7%3Af07%3Abbc%3A%3A2%2F64"
    "&allowedips=%3A%3A%2F1,8000%3A%3A%2F1"
    "&keepalive=15"
    "#route64-ipv6"
)

NODE_BLOCK = f"""
node {{
    route64: '{WG_LINK}'
}}
"""

GROUP_BLOCK = """
    IPv6WG {
        filter: name(route64)
        policy: select
        final: Final
        interrupt_connections: true
    }
"""


def main():
    prefix = sys.argv[1]
    dry = '--dry-run' in sys.argv
    db = f"{prefix}/honk.db"

    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")

    head_num = con.execute("SELECT active FROM head WHERE id=1").fetchone()[0]
    num, parent, root, sources, sha, byts = con.execute(
        "SELECT number, parent, root, sources, content_sha256, bytes FROM revision WHERE number=?",
        (head_num,)).fetchone()

    print(f"当前 head revision = {head_num}  (parent={parent}, origin=import/write)")
    arr = json.loads(sources)
    assert len(arr) == 1, f"期望 1 个 source，实际 {len(arr)}"
    content = arr[0]['content']

    print(f"原始 content: {len(content)} 字符")

    # ---- 幂等检查 ----
    if 'route64' in content:
        print("⚠️  content 里已有 route64，视为已应用，不重复插入")
        print("    如需重做，先手工清理。")
        return 0

    # ---- 插 node 段：在 subscription 段之后 ----
    if '\nsubscription {' in content:
        # 找 subscription 块的结束位置（下一个顶格 '}'）
        idx = content.index('\nsubscription {')
        # 从 idx 起找下一个行首 '}'
        end = content.find('\n}', idx)
        if end == -1:
            print("❌ 找不到 subscription 段结束位置")
            return 1
        insert_at = end + 2
        new_content = content[:insert_at] + NODE_BLOCK + content[insert_at:]
        print(f"✅ node 段已插入（subscription 段之后，位置 {insert_at}）")
    else:
        new_content = NODE_BLOCK + content
        print("✅ node 段已插入（文件开头）")

    # ---- 插 IPv6WG 组：放在 Final 组之后（group 段末尾）----
    marker = """    Final {
        filter: subtag(shunchang) && !name(regex: '(?i)排除|剩余|流量|官网|套餐|免费|订阅|到期|直连|expire|traffic')
        filter: subtag(JPVPS) && !name(regex: '(?i)排除|剩余|流量|官网|套餐|免费|订阅|到期|直连|expire|traffic')
        filter: subtag(USVPS) && !name(regex: '(?i)排除|剩余|流量|官网|套餐|免费|订阅|到期|直连|expire|traffic')
        filter: subtag(hongxing) && !name(regex: '(?i)排除|剩余|流量|官网|套餐|免费|订阅|到期|直连|expire|traffic')
        policy: min_moving_avg
    }
"""
    if marker in new_content:
        pos = new_content.index(marker) + len(marker)
        new_content = new_content[:pos] + GROUP_BLOCK + new_content[pos:]
        print("✅ IPv6WG 组已插入（Final 组之后）")
    else:
        print("❌ 找不到 Final 组锚点，未插入组（node 段已插入，但本次放弃写库）")
        return 1

    print(f"新 content: {len(new_content)} 字符 (+{len(new_content)-len(content)})")

    if dry:
        print("\n=== DRY RUN，不写库 ===")
        out = '/home/yu/.hermes/cache/scratch/honkdb/act_after.dae'
        open(out, 'w', encoding='utf-8').write(new_content)
        print(f"预览写到 {out}")
        print("\n--- node 段 ---")
        print(NODE_BLOCK.strip())
        print("\n--- IPv6WG 组 ---")
        print(GROUP_BLOCK.strip())
        return 0

    # ---- 构造新 sources ----
    new_sources_arr = json.loads(sources)
    new_sources_arr[0]['content'] = new_content
    new_sources_arr[0]['sha256'] = hashlib.sha256(new_content.encode('utf-8')).hexdigest()
    new_sources = json.dumps(new_sources_arr, separators=(',', ':'), ensure_ascii=False)

    new_sha = hashlib.sha256(new_sources.encode('utf-8')).hexdigest()
    # ⚠️ bytes = 所有 source 的 content 的 UTF-8 字节数之和（不是 sources JSON 的长度！）
    # honk 的 checked_sources() 校验: i64::try_from(total) != Some(bytes) → Corrupt。
    # 中文注释让字符数 < 字节数，这里必须按 encode 后算。
    new_bytes = sum(len(s['content'].encode('utf-8')) for s in new_sources_arr)
    assert new_bytes == len(new_sources_arr[0]['content'].encode('utf-8')), "多 source 时口径不同"

    now = int(__import__('time').time())
    new_num = head_num + 1

    con.execute(
        "INSERT INTO revision (number, parent, created_at, principal, origin, root, sources, content_sha256, bytes) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (new_num, head_num, now, 'control', 'write', root, new_sources, new_sha, new_bytes))
    con.execute("UPDATE head SET active=? WHERE id=1", (new_num,))
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    print(f"\n✅ 已写入 revision {new_num} (parent={head_num})")
    print(f"   content_sha256 = {new_sha}")
    print(f"   bytes          = {new_bytes}")
    print(f"   head.active    = {new_num}")

    # 校验
    ch = con.execute("SELECT active FROM head WHERE id=1").fetchone()[0]
    print(f"   回读 head.active = {ch}  {'✅' if ch == new_num else '❌'}")
    n2 = con.execute("SELECT number FROM revision WHERE number=?", (new_num,)).fetchone()
    print(f"   回读 revision {new_num} 存在: {'✅' if n2 else '❌'}")
    con.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
