import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

DEFAULT_PATHS = {"pdf_dirs": "books/pdf", "images_dirs": "books/images", "zip_dirs": "books/zip"}
DIR_FIELDS = tuple(DEFAULT_PATHS)
SPLIT_PREFIX = "images:split:"
OPTIONS = ("split_images", "fuzzy_jm")
USER_FIELDS = (*DIR_FIELDS, *OPTIONS, "jm_username", "jm_password", "nhentai_api_key")


def folder_list(values, field):
    # Accept both the original single directory and the new list.
    value = values.get(field, values.get(field[:-1], []))
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("文件夹路径必须是文本列表：" + field)
    return [item.strip() for item in value if item.strip()]


def user_changes(values):
    changes = {key: values[key] for key in USER_FIELDS if key in values}
    for field in DIR_FIELDS:
        if field not in changes and field[:-1] in values:
            changes[field] = values[field[:-1]]
    return changes


def validate(values, base):
    if not isinstance(values, dict):
        raise ValueError("配置必须是 JSON 对象")
    config = {}
    for field in DIR_FIELDS:
        paths = {}
        for item in folder_list(values, field):
            root = (base / Path(item).expanduser()).resolve()
            if not root.is_dir():
                raise ValueError(f"配置的文件夹不存在：{item}（{field}）")
            paths.setdefault(root, item)
        config[field] = list(paths.values())

    for field in OPTIONS:
        config[field] = values.get(field, False)
        if not isinstance(config[field], bool):
            raise ValueError("配置选项必须为布尔值：" + field)
    for field in ("jm_username", "jm_password", "nhentai_api_key", "admin_password_hash"):
        config[field] = values.get(field, "")
        if not isinstance(config[field], str):
            raise ValueError("配置字段必须为字符串")
    config["jm_username"] = config["jm_username"].strip()
    config["nhentai_api_key"] = config["nhentai_api_key"].strip()
    if bool(config["jm_username"]) != bool(config["jm_password"]):
        raise ValueError("JM 账号和密码必须同时填写")
    return config


def load_config(path, base):
    if path.exists():
        return validate(json.loads(path.read_text(encoding="utf-8")), base)
    return validate(default_paths(base), base)


def default_paths(base):
    return {key: [value] for key, value in DEFAULT_PATHS.items() if (base / value).is_dir()}


def save_config(path, config):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            json.dump(config, temp, ensure_ascii=False, indent=2)
            temp.write("\n")
            temp.close()
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()


def image_source(root, split):
    # Keep chapter and per-folder libraries separate when switching layouts.
    return (SPLIT_PREFIX if split else "images:") + str(root)


def roots(config, base):
    sources = {}
    for field in DIR_FIELDS:
        for item in config[field]:
            root = (base / Path(item).expanduser()).resolve()
            if field == "images_dirs":
                source = image_source(root, config["split_images"])
            else:
                source = ("zips:" if field == "zip_dirs" else "") + str(root)
            sources[source] = root
    return sources
