"""Downloads every model a PaddleX pipeline config names, and fails unless each one is on disk (run at image build)."""
import os
import sys

import yaml
from paddlex.inference.utils.official_models import official_models


def model_names(node):
    if isinstance(node, dict):
        if "model_name" in node:
            yield node["model_name"]
        for value in node.values():
            yield from model_names(value)
    elif isinstance(node, list):
        for value in node:
            yield from model_names(value)


with open(sys.argv[1]) as f:
    names = sorted(set(model_names(yaml.safe_load(f))))
for name in names:
    path = official_models[name]  # downloads it on first access
    if not os.path.isdir(path) or not os.listdir(path):
        sys.exit(f"{name}: nothing at {path}")
    print(name, path)
