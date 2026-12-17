"""Shared rustc option operands for admission classification and cache keys.

``VALUE_OPTIONS`` lists compiler options whose next argument is their value.
``buildlimits.priority_class`` uses it to distinguish option values from source
inputs, while ``buildlimits.outcome_key_arguments`` uses it to keep separate
and attached option forms consistent. A change to this shared list
affects both classification and request identity.
"""

VALUE_OPTIONS = frozenset({
    "--allow",
    "--cap-lints",
    "--check-cfg",
    "--cfg",
    "--codegen",
    "--crate-name",
    "--crate-type",
    "--crate-version",
    "--diagnostic-width",
    "--deny",
    "--edition",
    "--emit",
    "--error-format",
    "--extern",
    "--forbid",
    "--json",
    "--lint-cap",
    "--out-dir",
    "--remap-path-prefix",
    "--sysroot",
    "--target",
    "-A",
    "-C",
    "-D",
    "-F",
    "-L",
    "-W",
    "-l",
    "-Z",
    "-o",
})
