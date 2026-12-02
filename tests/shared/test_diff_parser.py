"""Unit tests for dt_shared.diff_parser (Unified Diff parsing, truncated hunks, Python AST)."""

from dt_shared.diff_parser import (
    extract_file_contexts,
    parse_unified_diff,
    select_file_contexts_round_robin,
)
from dt_shared.sanitizer import SanitizePolicy, sanitize_diff
from dt_shared.schemas import FileContextSnippet


def test_parse_unified_diff_extracts_line_numbers_counts_and_docs_flag() -> None:
    code_diff = (
        "diff --git a/app/service.py b/app/service.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/app/service.py\n"
        "+++ b/app/service.py\n"
        "@@ -4,3 +4,5 @@ class CouponService:\n"
        "     async def claim(self, coupon_id: int) -> bool:\n"
        "-        row = await self.repo.get(coupon_id)\n"
        "+        row = await self.repo.get_for_update(coupon_id)\n"
        "+        if row.remaining <= 0:\n"
        "+            return False\n"
        "         return True\n"
    )
    summary = parse_unified_diff(code_diff)

    assert len(summary.files) == 1
    f = summary.files[0]
    assert f.file_path == "app/service.py"
    assert f.change_type == "modified"
    assert f.added_line_count == 3
    assert f.removed_line_count == 1
    assert f.added_line_numbers == [5, 6, 7]
    assert summary.substantive_changed_lines == 4
    assert summary.is_docs_or_config_only is False

    docs_diff = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1 +1,2 @@\n"
        " # Title\n"
        "+More docs\n"
    )
    docs_summary = parse_unified_diff(docs_diff)
    assert docs_summary.is_docs_or_config_only is True


def test_parse_unified_diff_tolerates_line_truncated_hunk_from_sanitizer() -> None:
    body = "\n".join([f"+    x_{i} = {i}" for i in range(30)])
    raw_diff = (
        "diff --git a/src/heavy.py b/src/heavy.py\n"
        "--- a/src/heavy.py\n"
        "+++ b/src/heavy.py\n"
        "@@ -1,1 +1,31 @@\n"
        " def heavy():\n"
        f"{body}\n"
    )
    truncated_diff, report = sanitize_diff(
        raw_diff,
        policy=SanitizePolicy(max_files=5, max_lines=12),
    )
    assert report.truncated_lines is True

    summary = parse_unified_diff(truncated_diff)
    assert len(summary.files) == 1
    assert summary.files[0].file_path == "src/heavy.py"
    assert summary.files[0].added_line_count > 0


def test_extract_file_contexts_uses_python_ast_for_methods_classes_and_masks_neighbor_secrets() -> (
    None
):
    py_source = "\n".join(
        [
            "import asyncio",
            "",
            "class PaymentService:",
            '    INTERNAL_SECRET = "sk-cody-live-neighborsecret12345678"',
            "",
            "    @staticmethod",
            "    async def charge(user_id: int, amount: int) -> bool:",
            '        api_password = "unchanged-neighbor-secret"',
            "        await asyncio.sleep(0.01)",
            "        return amount > 0",
            "",
            "class OrderModel:",
            "    __tablename__ = 'orders'",
            "    status = 'pending'",
        ]
    )
    diff_text = (
        "diff --git a/app/payment.py b/app/payment.py\n"
        "--- a/app/payment.py\n"
        "+++ b/app/payment.py\n"
        "@@ -8,2 +8,3 @@ class PaymentService:\n"
        '         api_password = "unchanged-neighbor-secret"\n'
        "+        await asyncio.sleep(0.01)\n"
        "         return amount > 0\n"
        "@@ -12,2 +13,3 @@ class OrderModel:\n"
        "     __tablename__ = 'orders'\n"
        "+    status = 'pending'\n"
    )

    parsed = parse_unified_diff(diff_text)
    snippets = extract_file_contexts(parsed, {"app/payment.py": py_source})

    assert len(snippets) == 2

    method_snip = snippets[0]
    assert method_snip.symbol_name == "PaymentService.charge"
    # Includes @staticmethod decorator at line 6 through return at line 10
    assert method_snip.start_line == 6
    assert method_snip.end_line == 10
    assert "@staticmethod" in method_snip.content
    assert "unchanged-neighbor-secret" not in method_snip.content
    assert "[REDACTED]" in method_snip.content

    class_snip = snippets[1]
    assert class_snip.symbol_name == "OrderModel"
    assert class_snip.start_line == 12
    assert class_snip.end_line == 14


def test_extract_file_contexts_handles_pure_deletion_hunks_and_non_python_windows() -> None:
    py_source = "\n".join(
        [
            "def delete_item(item_id: int) -> None:",
            "    execute_delete(item_id)",
        ]
    )
    # Pure removal of a lock line inside delete_item (0 added lines, 1 removed line)
    deletion_diff = (
        "diff --git a/app/repo.py b/app/repo.py\n"
        "--- a/app/repo.py\n"
        "+++ b/app/repo.py\n"
        "@@ -1,3 +1,2 @@\n"
        " def delete_item(item_id: int) -> None:\n"
        "-    acquire_lock(item_id)\n"
        "     execute_delete(item_id)\n"
        "diff --git a/db/idx.sql b/db/idx.sql\n"
        "--- a/db/idx.sql\n"
        "+++ b/db/idx.sql\n"
        "@@ -1,1 +1,2 @@\n"
        " CREATE TABLE orders (id INT, user_id INT, created_at TIMESTAMPTZ);\n"
        "+CREATE INDEX idx_orders_user_created ON orders (user_id, created_at DESC);\n"
    )
    sql_source = (
        "CREATE TABLE orders (id INT, user_id INT, created_at TIMESTAMPTZ);\n"
        "CREATE INDEX idx_orders_user_created ON orders (user_id, created_at DESC);\n"
    )

    parsed = parse_unified_diff(deletion_diff)
    snippets = extract_file_contexts(
        parsed,
        {"app/repo.py": py_source, "db/idx.sql": sql_source},
        context_window=5,
    )

    assert len(snippets) == 2
    assert snippets[0].symbol_name == "delete_item"
    assert snippets[1].language == "sql"
    assert snippets[1].symbol_name is None
    assert "CREATE INDEX idx_orders_user_created" in snippets[1].content


def test_extract_file_contexts_falls_back_to_window_on_invalid_python_syntax_and_nested_funcs() -> (
    None
):
    broken_py = "def incomplete_func(\n    x = 1\n    y = 2\n"
    broken_diff = (
        "diff --git a/app/broken.py b/app/broken.py\n"
        "--- a/app/broken.py\n"
        "+++ b/app/broken.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def incomplete_func(\n"
        "     x = 1\n"
        "+    y = 2\n"
    )
    broken_snippets = extract_file_contexts(
        parse_unified_diff(broken_diff),
        {"app/broken.py": broken_py},
        context_window=2,
    )
    assert len(broken_snippets) == 1
    assert broken_snippets[0].symbol_name is None
    assert "y = 2" in broken_snippets[0].content

    nested_py = "\n".join(
        [
            "def outer():",
            "    x = 1",
            "    def inner():",
            "        return x + 1",
            "    return inner()",
        ]
    )
    nested_diff = (
        "diff --git a/app/nested.py b/app/nested.py\n"
        "--- a/app/nested.py\n"
        "+++ b/app/nested.py\n"
        "@@ -3,2 +3,2 @@ def outer():\n"
        "     def inner():\n"
        "-        return x\n"
        "+        return x + 1\n"
    )
    nested_snippets = extract_file_contexts(
        parse_unified_diff(nested_diff),
        {"app/nested.py": nested_py},
    )
    assert len(nested_snippets) == 1
    assert nested_snippets[0].symbol_name == "outer.inner"
    assert nested_snippets[0].start_line == 3
    assert nested_snippets[0].end_line == 4


def test_parse_unified_diff_handles_multi_file_fair_share_truncation_markers() -> None:
    file_a_body = "\n".join(f"+    a_{i} = {i}" for i in range(40))
    file_b_body = "\n".join(f"+    b_{i} = {i}" for i in range(40))
    raw_diff = (
        "diff --git a/src/alpha.py b/src/alpha.py\n"
        "--- a/src/alpha.py\n"
        "+++ b/src/alpha.py\n"
        "@@ -1,0 +1,40 @@\n"
        f"{file_a_body}\n"
        "diff --git a/src/beta.py b/src/beta.py\n"
        "--- a/src/beta.py\n"
        "+++ b/src/beta.py\n"
        "@@ -1,0 +1,40 @@\n"
        f"{file_b_body}\n"
    )
    sanitized, report = sanitize_diff(raw_diff, policy=SanitizePolicy(max_files=5, max_lines=30))
    assert report.truncated_lines is True
    assert set(report.truncated_files) == {"src/alpha.py", "src/beta.py"}

    parsed = parse_unified_diff(sanitized)
    assert [f.file_path for f in parsed.files] == ["src/alpha.py", "src/beta.py"]
    # Each file gets 15 lines total: 4 headers + 10 added lines + 1 truncation marker
    assert parsed.files[0].added_line_count == 10
    assert parsed.files[0].added_line_numbers == list(range(1, 11))
    assert parsed.files[1].added_line_count == 10
    assert parsed.files[1].added_line_numbers == list(range(1, 11))


def test_select_file_contexts_round_robin_prevents_early_file_starvation() -> None:
    contexts = [
        *[
            FileContextSnippet(
                file_path="src/big.py",
                language="python",
                symbol_name=f"big_fn_{i}",
                start_line=i + 1,
                end_line=i + 2,
                content=f"def big_fn_{i}(): pass",
            )
            for i in range(10)
        ],
        FileContextSnippet(
            file_path="src/second.py",
            language="python",
            symbol_name="second_fn",
            start_line=1,
            end_line=2,
            content="def second_fn(): pass",
        ),
        FileContextSnippet(
            file_path="src/third.py",
            language="python",
            symbol_name="third_fn",
            start_line=1,
            end_line=2,
            content="def third_fn(): pass",
        ),
    ]

    picked = select_file_contexts_round_robin(contexts, 4)
    assert len(picked) == 4
    picked_paths = [c.file_path for c in picked]
    assert picked_paths == ["src/big.py", "src/second.py", "src/third.py", "src/big.py"]
