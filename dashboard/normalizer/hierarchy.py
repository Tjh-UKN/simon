from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set


@dataclass(frozen=True)
class HierNode:
    name: str
    path: str
    depth: int
    has_children: bool
    is_leaf: bool
    leaf_count: int


@dataclass
class _NodeRecord:
    path: str
    depth: int
    direct_modules: Set[str] = field(default_factory=set)
    descendant_modules: Set[str] = field(default_factory=set)


class HierarchyIndex:
    """
    Immutable view of the hierarchy built for a given step.
    It stores the tree shape plus the mapping from every node to the modules that live under it.
    """

    def __init__(self, separator: str):
        self.separator = separator
        self._nodes: Dict[str, _NodeRecord] = {"": _NodeRecord(path="", depth=0)}
        self._children: Dict[str, Set[str]] = {}

    # -- tree population -------------------------------------------------
    def add_entry(self, module: str, tokens: Sequence[str]) -> None:
        """
        Register a module (already split and tail-masked) in the tree.
        """
        if not tokens:
            return
        parent = ""
        root = self._nodes[""]
        root.descendant_modules.add(module)

        for idx in range(1, len(tokens) + 1):
            path = self.separator.join(tokens[:idx])
            record = self._nodes.get(path)
            if record is None:
                record = _NodeRecord(path=path, depth=idx)
                self._nodes[path] = record
            record.descendant_modules.add(module)

            if parent not in self._children:
                self._children[parent] = set()
            self._children[parent].add(path)

            if idx == len(tokens):
                record.direct_modules.add(module)

            parent = path

    def finalize(self) -> None:
        """
        Convert child sets to sorted tuples for deterministic traversal.
        """
        for key, value in list(self._children.items()):
            self._children[key] = tuple(sorted(value))

    # -- consumers -------------------------------------------------------
    def _canonical_path(self, path: Optional[str]) -> str:
        if not path:
            return ""
        return path.strip()

    def _last_token(self, path: str) -> str:
        if not path:
            return "Root"
        return path.split(self.separator)[-1]

    def children(self, parent_path: Optional[str]) -> List[HierNode]:
        key = self._canonical_path(parent_path)
        child_paths = self._children.get(key, ())
        result: List[HierNode] = []
        for child_path in child_paths:
            record = self._nodes[child_path]
            child_children = self._children.get(child_path, ())
            node = HierNode(
                name=self._last_token(child_path),
                path=child_path,
                depth=record.depth,
                has_children=bool(child_children),
                is_leaf=bool(record.direct_modules),
                leaf_count=len(record.descendant_modules),
            )
            result.append(node)
        result.sort(key=lambda item: item.name)
        return result

    def modules_for(self, path: Optional[str], *, scope: str) -> Set[str]:
        """
        Return the set of original module names that should be selected when the
        hierarchy cursor points at ``path``.

        ``scope`` accepts:
        - "descendants" (default): include every module under the node.
        - "children": include modules that terminate at the node or at any of its
          direct children. Falls back to descendants when empty.
        """
        key = self._canonical_path(path)
        record = self._nodes.get(key)
        if record is None:
            return set()

        if scope == "children":
            modules: Set[str] = set(record.direct_modules)
            for child_path in self._children.get(key, ()):
                child_record = self._nodes[child_path]
                if child_record.direct_modules:
                    modules.update(child_record.direct_modules)
            return modules

        return set(record.descendant_modules)

    # -- extra node info helpers (for search/UI) ------------------------
    def node_info(self, path: Optional[str]) -> Optional[HierNode]:
        """
        Build a HierNode for an arbitrary path in this index, or None if
        the path does not exist.
        """
        key = self._canonical_path(path)
        record = self._nodes.get(key)
        if record is None:
            return None
        child_paths = self._children.get(key, ())
        return HierNode(
            name=self._last_token(key),
            path=key,
            depth=record.depth,
            has_children=bool(child_paths),
            is_leaf=bool(record.direct_modules),
            leaf_count=len(record.descendant_modules),
        )

    def iter_paths(self, parent_path: Optional[str] = None) -> List[str]:
        """
        Return every node path under parent_path (exclusive).
        """
        base = self._canonical_path(parent_path)
        paths: List[str] = []
        stack = [base]
        visited = set()
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            for child in self._children.get(current, ()):
                paths.append(child)
                stack.append(child)
        return paths


class HierarchyBuilder:
    """
    Utility that converts raw module names into ``HierarchyIndex`` instances.
    """

    def __init__(self, *, separator: str = "."):
        self._sep = separator or "."

    def build(self, modules: Iterable[str]) -> HierarchyIndex:
        index = HierarchyIndex(self._sep)
        unique_modules: Set[str] = {name for name in modules if name}
        for module in unique_modules:
            tokens = self._tokens(module)
            if not tokens:
                continue
            index.add_entry(module, tokens)
        index.finalize()
        return index

    # -- helpers ---------------------------------------------------------
    def _tokens(self, name: str) -> List[str]:
        raw = [part for part in name.split(self._sep) if part != ""]
        return raw if raw else []
