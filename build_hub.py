import ast
import json
import pathlib
import re

MODULES_DIR = pathlib.Path("docs/hub/modules")
OUT_JSON = pathlib.Path("docs/hub/modules.json")

catalog = []

for py_file in sorted(MODULES_DIR.glob("*.py")):
  if py_file.name.startswith("__"):
    continue

  tree = ast.parse(py_file.read_text(encoding="utf-8"))
  doc = ast.get_docstring(tree) or ""

  meta = {}
  for line in doc.splitlines():
    match = re.match(r"^@(\w+):\s*(.+)$", line.strip())
    if match:
      meta[match.group(1).lower()] = match.group(2).strip()

  catalog.append({
      "id": py_file.stem,
      "name": meta.get("name", py_file.stem),
      "version": meta.get("version", "1.0.0"),
      "author": meta.get("author", "@unknown"),
      "tags": [t.strip() for t in meta.get("tags", "Утилиты").split(",")],
      "commands": [
          c.strip() for c in meta.get("commands", f".{py_file.stem}").split(",")
      ],
      "description": meta.get(
          "description",
          doc.splitlines()[0] if doc else "Модуль для Celestia.",
      ),
      "file": f"modules/{py_file.name}",
      "icon": meta.get("icon", "spark"),
      "color": meta.get("color", "purple"),
  })

OUT_JSON.write_text(
    json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(f"Собрано модулей: {len(catalog)} -> {OUT_JSON}")
