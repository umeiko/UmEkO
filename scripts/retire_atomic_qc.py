"""Preview or disable unchanged agents imported from atomic-qc-skills-v1.0.0."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os

from umeko.server.admin_skill.scripts.admin_api import AdminAPIError, AdminClient

logger = logging.getLogger(__name__)
ENDPOINT = "/admin/v1/agents"
# SHA-256 of each original agent-definitions.json entry without "enabled".
# Model bindings and groups are deployment settings and survive the PUT.
STOCK = {
    "qc-architecture-description": "6ce8cb148a8b162778b8175f574110d5d66445c2cc06a0804a3f114953707687",
    "qc-flowchart-steps": "5ab39524edf569198eb819be28c5872591cda10f8b0f3a3746119ecbbb1ba178",
    "qc-io-description": "c82a0ce25a91eecccf0977129f79972db5b13ea09756471bc83f1db85fe3a2de",
    "qc-network-topology": "a62fb7b208deaee367b1b76ad762efaeed305e1ea5eeed4f8df08bc201db1291",
    "qc-ui-actual": "5095440c4a5c17d442daaa6896eb05687a2a7a4b6287142886bc8061f799190d",
    "qc-ui-wording": "b623df6428e3662ede57fb35633a2cf41b1c6b0793c05708d66e86cc8f7805d3",
    "qc-ui-details": "c3820a01805b4edac94a3654213ec59a8c0fbc35869116f48276b50c3ca692f7",
    "qc-ui-sensitive": "7e8dadef08e2c6065202cc9e1fedbf0632f20ed358cf55d06694961d4f90f8bc",
    "qc-ui-procedure": "b983599780c79ca7ca3ebd34949f0c2e0ca8a713846fe811c64a890875672660",
    "qc-image-clarity": "290a087ffb98f0ab98473b03ec96685fc4e91cec065300119ff4767c523e5ff5",
    "qc-image-resize": "030a7413fa6289fa88722ef602bf2c4f25e51932a9b98605f986b80b8630abc3",
    "qc-hyperlink-target": "6586c174495130baffca36722774efb4468b765c1edbd8d636e53202cfaac0e2",
}


def matches_stock(agent):
    fields = ("slug", "name", "version", "description", "system_prompt", "skill_names")
    definition = {key: agent.get(key) for key in fields}
    encoded = json.dumps(definition, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest() == STOCK.get(agent["slug"])


def retire(client, *, apply=False):
    selected = []
    for agent in client.request("GET", ENDPOINT)["agents"]:
        slug = agent["slug"]
        if slug not in STOCK or not agent["enabled"]:
            continue
        if not matches_stock(agent):
            logger.warning("保留已定制的智能体 %s", slug)
            continue
        if apply:
            path = f"{ENDPOINT}/{agent['id']}"
            current = client.request("GET", path)
            if current != agent:
                logger.warning("检查期间配置发生变化，跳过 %s", slug)
                continue
            metadata = {"id", "created_at", "updated_at", "endpoints"}
            payload = {key: value for key, value in current.items() if key not in metadata}
            client.request("PUT", path, {**payload, "enabled": False})
            if client.request("GET", path)["enabled"]:
                raise RuntimeError(f"未能确认 {slug} 已停用，请核对管理台")
        selected.append(slug)
        logger.info("%s %s", "已停用" if apply else "拟停用", slug)
    return selected


def main():
    parser = argparse.ArgumentParser(description="默认仅预览原子质检智能体的停用范围")
    parser.add_argument("--apply", action="store_true", help="停用原版智能体，保留技能和配置")
    args = parser.parse_args()
    status = 0
    try:
        with AdminClient(
            os.environ["UMEKO_ADMIN_URL"], os.environ["UMEKO_ADMIN_USERNAME"], os.environ["UMEKO_ADMIN_PASSWORD"],
            ca_file=os.getenv("UMEKO_ADMIN_CA_FILE"), proxy=os.getenv("UMEKO_ADMIN_PROXY"),
        ) as client:
            selected = retire(client, apply=args.apply)
            logger.info("%s，共 %d 个", "已停用" if args.apply else "仅预览", len(selected))
    except (KeyError, ValueError, AdminAPIError, OSError, RuntimeError) as exc:
        logger.error("操作中止，请检查配置和已处理的条目。%s", exc)
        status = 1
    return status


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(main())
