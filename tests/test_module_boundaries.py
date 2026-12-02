"""The Cycle engine and shared Request validator load independently of the AWS SDK, and the
Lambda package independently of the CLI's dependencies."""

import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import alertx

import pytest


@pytest.mark.parametrize("module", ["alertx.engine", "alertx.validation", "alertx.probe_match"])
def test_importing_module_loads_neither_boto3_nor_botocore(module: str) -> None:
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys, {module}; "
            "print(sorted({m.split('.')[0] for m in sys.modules} & {'boto3', 'botocore'}))",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert loaded == "[]"


@pytest.mark.parametrize("module", ["alertx.handler", "alertx.settings"])
def test_lambda_handler_loads_without_click_or_yaml(module: str) -> None:
    """The Lambda runtime has neither: both are CLI-only dependencies."""
    subprocess.run([sys.executable, '-c',
                    f"import sys; sys.modules['click'] = sys.modules['yaml'] = None; import {module}"], check=True)


def test_no_lambda_module_imports_yaml() -> None:
    """Every module the Lambda package holds (terraform/package.tf: src/alertx/*.py) loads
    without PyYAML: only alertx.cli may use it."""
    package = Path(alertx.__file__).parent
    modules = sorted(f"alertx.{p.stem}" for p in package.glob("*.py") if p.stem not in ("__init__", "aws_faults"))
    assert "alertx.settings" in modules and "alertx.cli" not in modules
    subprocess.run([sys.executable, "-c",
                    "import sys; sys.modules['yaml'] = None\n" + "".join(f"import {m}\n" for m in modules)], check=True)


def test_only_the_teardown_journal_touches_its_data() -> None:
    """``alertx teardown`` reads and writes its journal through the Journal's methods: the
    journal's shape is in one place."""
    import ast

    from alertx.cli import teardown

    tree = ast.parse(Path(teardown.__file__).read_text())
    journal, = (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Journal")
    inside = {id(n) for n in ast.walk(journal)}
    outside = [n.lineno for n in ast.walk(tree)
               if isinstance(n, ast.Attribute) and n.attr == "data" and id(n) not in inside]
    assert outside == []


READ = re.compile(r"(describe|get|list|head|batch_get|transact_get|select|lookup)_\w+|scan|query")
"""The AWS operations that read, by their name."""
CLIENT_READS = {"get_paginator", "get_waiter"}
"""The client methods that read through an operation: a paginator's pages, a waiter's polls."""


def cli_trees() -> dict[str, Any]:
    import ast

    from alertx import cli

    return {path.stem: ast.parse(path.read_text()) for path in sorted(Path(cli.__file__).parent.glob("*.py"))}


def client_operations(trees: dict[str, Any]) -> set[str]:
    """The client methods of each AWS service alertx.cli makes a client of
    (``client("<service>", ...)``), as botocore names them."""
    import ast

    import botocore.session
    from botocore import xform_name

    services = {call.args[0].value for tree in trees.values() for call in ast.walk(tree)
                if isinstance(call, ast.Call) and call.args and isinstance(call.args[0], ast.Constant)
                and getattr(call.func, "attr", getattr(call.func, "id", None)) == "client"}
    loader = botocore.session.get_session().get_component("data_loader")
    assert {"s3", "dynamodb", "ec2", "lambda", "scheduler"} <= services
    return {xform_name(operation) for service in services
            for operation in loader.load_service_model(service, "service-2")["operations"]}


def read_operations(trees: dict[str, Any]) -> set[str]:
    """The client methods that read, of each AWS service alertx.cli makes a client of."""
    return {name for name in client_operations(trees) if READ.fullmatch(name)} | CLIENT_READS


def mutation_sites(trees: dict[str, Any], modules: tuple[str, ...], helpers: set[str]) -> list[str]:
    """Each call site in ``modules`` that may change AWS: an operation, not a read, of a client
    alertx.cli makes, or one of ``helpers`` (a method by its name, or an alertx.cli function by
    ``module.function``), resolved as
    ``resolved`` does (a literal ``getattr`` too). Named ``module.function:operation``, the
    function the outermost it is made in; a second site in one function ``#2``."""
    mutations = client_operations(trees) - read_operations(trees)
    sites: list[str] = []
    for module in modules:
        for _, target, outer in resolved(module, trees[module]):
            operation = target.rsplit(".", 1)[-1] if target else ""
            if target and (target in helpers or operation in helpers
                           or target.startswith("AWS.") and operation in mutations):
                site = f"{module}.{outer.name if outer else '<module>'}:{operation}"
                sites.append(site if site not in sites else f"{site}#{sum(s.split('#')[0] == site for s in sites) + 1}")
    return sites


def mutating_helpers(trees: dict[str, Any]) -> set[str]:
    """``module.function`` of each function of alertx.cli that changes AWS: it calls an operation, not a
    read, of a client alertx.cli makes, or another such function, however it imports it."""
    reads = read_operations(trees)
    return helpers_calling(trees, client_operations(trees) - reads)


def scopes(tree: Any) -> dict[int, list[Any]]:
    """Each node's enclosing scopes, innermost first: its functions, then the module."""
    import ast

    enclosing: dict[int, list[Any]] = {}

    def visit(node: Any, outer: list[Any]) -> None:
        enclosing[id(node)] = outer
        inner = [node, *outer] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else outer
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(tree, [tree])
    return enclosing


def bindings(scope: Any) -> dict[str, str]:
    """The names an import in ``scope`` itself binds to a module of alertx.cli (``bucket``) or
    to one of its functions (``bucket.versions``): ``from . import x [as y]``,
    ``from .x import f [as g]``, and their ``alertx.cli`` spellings."""
    import ast

    def own(node: Any) -> Iterator[Any]:  # its statements, not those of a function inside it
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                yield child
                yield from own(child)
            elif isinstance(child, ast.ClassDef) and isinstance(node, ast.Module):
                yield from own(child)  # a class body binds in the class: only its own methods see it, by self

    bound: dict[str, str] = {}
    for node in own(scope):
        if isinstance(node, ast.ImportFrom):
            package = node.module if node.level == 0 else ".".join(filter(None, ["alertx.cli", node.module]))
            for alias in node.names:
                if package == "alertx.cli":
                    bound[alias.asname or alias.name] = alias.name
                elif package and package.startswith("alertx.cli."):
                    bound[alias.asname or alias.name] = f"{package.removeprefix('alertx.cli.')}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("alertx.cli.") and alias.asname:
                    bound[alias.asname] = alias.name.removeprefix("alertx.cli.")
    return bound


def resolved(module: str, tree: Any) -> Iterator[tuple[Any, str | None, Any]]:
    """Each call in the module ``tree``, what it calls, its import bindings resolved where it is
    made: ``module.function`` of a function of alertx.cli, ``AWS.<method>`` of any other method,
    or None; and the outermost function it is made in (None: the module's own code).
    ``getattr(x, "name")(...)`` with a literal name counts as ``x.name(...)``."""
    import ast

    enclosing = scopes(tree)
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        bound: dict[str, str] = {}
        for scope in reversed(enclosing[id(call)]):  # the innermost binding wins
            bound |= bindings(scope)
        outer = enclosing[id(call)][-2] if len(enclosing[id(call)]) > 1 else None
        func = call.func
        if isinstance(func, ast.Call) and isinstance(func.func, ast.Name) and func.func.id == "getattr" \
                and len(func.args) >= 2 and isinstance(func.args[1], ast.Constant) and isinstance(func.args[1].value, str):
            func = ast.Attribute(value=func.args[0], attr=func.args[1].value)
        match func:
            case ast.Attribute(value=ast.Name(id=name), attr=attr) if name in bound and "." not in bound[name]:
                yield call, f"{bound[name]}.{attr}", outer
            case ast.Attribute(attr=attr):
                yield call, f"AWS.{attr}", outer
            case ast.Name(id=name) if name in bound:
                yield call, bound[name] if "." in bound[name] else None, outer
            case ast.Name(id=name):
                yield call, f"{module}.{name}", outer
            case _:
                yield call, None, outer


def helpers_calling(trees: dict[str, Any], operations: set[str]) -> set[str]:
    """``module.function`` of each function in alertx.cli that calls one of ``operations`` of a
    client (the reads, or the operations that change AWS), or another such function, however it
    imports it. Only a module's own functions: a method is called through its object, which the
    rule doesn't follow (a reading method of a helper's, as ``Staged.state``, is named in the rule
    itself)."""
    import ast

    calls: dict[str, set[str]] = {}
    for module, tree in trees.items():
        own = {id(n) for n in tree.body if isinstance(n, ast.FunctionDef)}
        for _, target, outer in resolved(module, tree):
            if outer is not None and id(outer) in own and target is not None:
                calls.setdefault(f"{module}.{outer.name}", set()).add(
                    "AWS" if target.startswith("AWS.") and target[4:] in operations else target)
    calling = {"AWS"}
    while grown := {f for f, c in calls.items() if c & calling} - calling:
        calling |= grown
    return calling - {"AWS"}


PRE_LOCK = {"stacks.default_name", "stacks.resolve_stack"}
"""The reads ``alertx teardown`` makes before it takes its lock: who it is, and which stack."""


def teardown_bypasses() -> list[str]:
    """Each call in teardown.py, outside its reader, that reads AWS itself."""
    import ast

    trees = cli_trees()
    reads = read_operations(trees)
    helpers = helpers_calling(trees, reads)
    assert {"bucket.versions", "bucket.read_record", "resources.observe"} <= helpers  # the rule sees them
    tree = trees["teardown"]
    reader, = (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TeardownReads")
    command, = (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "teardown_command")
    inside = {id(n) for n in ast.walk(reader)}
    before_lock = {id(n) for n in ast.walk(command)}
    bypass = []
    for call, target, _ in (*resolved("teardown", tree), *resolved("gate", trees["gate"])):
        if id(call) in inside or target is None:
            continue
        if target in helpers and not (target in PRE_LOCK and id(call) in before_lock):
            bypass.append(f"{call.lineno}: {target}")
        elif target.startswith("AWS.") and (target[4:] in reads or target[4:] == "state"):
            bypass.append(f"{call.lineno}: {target[4:]}")
    return bypass


def test_teardown_reads_aws_only_through_its_reader() -> None:
    """Every AWS read teardown makes goes through its injected reader, TeardownReads: the
    gate's fault matrix scripts them there. Teardown itself calls no client read method, no
    paginator or waiter, no helper that reads (``terraform state list`` either), however it
    is imported, aliased or looked up by ``getattr``, but the stack's resolution in the
    command, before the lock. A method of teardown's that shares a name with a read
    operation (``scan``) counts as one: name it otherwise."""
    assert teardown_bypasses() == []


def test_no_cli_module_but_the_teardown_journal_touches_its_data() -> None:
    """The journal's data is read and written by the Journal's methods alone, in every module
    of alertx.cli: teardown's reader and any module the gate adds too."""
    import ast

    from alertx import cli

    outside = []
    for path in sorted(Path(cli.__file__).parent.glob("*.py")):
        tree = ast.parse(path.read_text())
        journals = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Journal"]
        inside = {id(n) for journal in journals for n in ast.walk(journal)}
        outside += [f"{path.name}:{n.lineno}" for n in ast.walk(tree)
                    if isinstance(n, ast.Attribute) and n.attr == "data" and id(n) not in inside]
    assert outside == []


def test_reservation_defaults_are_available_to_teardown() -> None:
    from alertx.ports import DEFAULT_TENANCY, INSTANCE_PLATFORM

    assert (INSTANCE_PLATFORM, DEFAULT_TENANCY) == ('Linux/UNIX', 'default')


def test_destroy_file_reads_go_through_the_export_reader() -> None:
    import ast

    trees = cli_trees()
    bypass = []
    for module in ("gate", "teardown"):
        tree = trees[module]
        allowed = {node for cls in tree.body if isinstance(cls, ast.ClassDef) and cls.name == "TeardownReads"
                   for method in cls.body if isinstance(method, ast.FunctionDef) and method.name == "export_digest"
                   for node in ast.walk(method)}
        journal_reads = {
            ("Journal", "load"): "self.local.read_text()",  # Recover the journal when its bucket is gone.
            ("Teardown", "seed_local"): "path.read_text()",  # Read this machine's copy for disclosure.
        }
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef):
                for method in cls.body:
                    if isinstance(method, ast.FunctionDef) and (cls.name, method.name) in journal_reads:
                        allowed.update(node for node in ast.walk(method) if isinstance(node, ast.Call)
                                       and ast.unparse(node) == journal_reads[cls.name, method.name])
        for node in ast.walk(tree):
            if node in allowed:
                continue
            if (isinstance(node, ast.Call) and (getattr(node.func, "attr", None) in {"read_bytes", "read_text", "open"}
                                                or getattr(node.func, "id", None) == "open")
                or isinstance(node, ast.alias) and node.name == "hashlib"
                or isinstance(node, ast.ImportFrom) and node.module == "hashlib"
                or isinstance(node, ast.Name) and node.id == "hashlib"):
                bypass.append(f"{module}:{node.lineno}")
    assert bypass == []


GUARDED = {"cancel_capacity_reservation": {"before_cancel"}, "delete_tags": {"before_handover"},
           "update_schedule": {"before_fence_write", "before_restore_write"},
           "put_function_concurrency": {"before_fence_write", "before_restore_write"},
           "delete_function_concurrency": {"before_restore_write"},
           "delete_batch": {"before_version_batch"}, "delete_bucket": {"before_delete_bucket"}}
"""Each destructive call teardown makes but the destroy, and the gate methods that may guard it:
``bucket.delete_batch`` is the state's one DeleteObjects."""
STATE_DELETES = {"delete_objects": {"delete_batch"}, "delete_object": {"delete_if", "deploy_lock"}}
"""Each S3 delete of an object or its versions, and the only functions of ``alertx.cli.bucket``
that may make it: ``delete_batch``, guarded as GUARDED says; ``delete_if``, conditional on the
ETag this run wrote, which S3 checks as it deletes (the lock's release, the journal's removal in
a bucket without versioning); and the deploy lock's release, deploy's own (put with
If-None-Match), around the destroy's apply."""


def names(node: Any) -> list[str | None]:
    import ast

    return [n.id if isinstance(n, ast.Name) else None for n in (node.elts if isinstance(node, ast.Tuple) else [node])]


def answered(gate: Any, name: str, mutation: Any) -> bool:
    """A batch of version deletes names what its gate method answered (``allowed, ... =``),
    not the batch it asked about."""
    import ast

    if name != "delete_batch":
        return True
    first = names(gate.targets[0])[0] if isinstance(gate, ast.Assign) else None
    return mutation is not None and first is not None and names(mutation.args[-1]) == [first]


def scoped_delete(function: Any, call: Any) -> bool:
    """A delete of STATE_DELETES in its function of ``alertx.cli.bucket`` names only what that
    function holds: ``delete_batch`` the batch it is given; ``delete_if`` the key it is given,
    with a handler that signs the ETag it is given as If-Match registered for the DeleteObject's
    signing; the deploy lock's release the bucket and key it put."""
    import ast

    keywords = {k.arg: k.value for k in call.keywords}
    params = [a.arg for a in function.args.args]
    if function.name == "delete_batch":
        objects = keywords.get("Delete")
        return isinstance(objects, ast.Dict) and any(
            isinstance(k, ast.Constant) and k.value == "Objects" and names(v) == ["batch"]
            for k, v in zip(objects.keys, objects.values))
    if function.name == "delete_if":
        event = "before-sign.s3.DeleteObject"
        signers = {inner.name for inner in ast.walk(function) if isinstance(inner, ast.FunctionDef) and inner is not function
                   and any(isinstance(n, ast.Assign) and names(n.value) == [params[3]] and any(
                       isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and t.slice.value == "If-Match"
                       for t in n.targets) for n in ast.walk(inner))}
        events = {t.id for n in ast.walk(function) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
                  and n.value.value == event for t in n.targets if isinstance(t, ast.Name)}
        registered = any(isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "register" and len(n.args) == 2
                         and (isinstance(n.args[0], ast.Constant) and n.args[0].value == event
                              or names(n.args[0])[0] in events) and names(n.args[1])[0] in signers
                         for n in ast.walk(function))
        return registered and names(keywords.get("Key")) == [params[2]] and names(keywords.get("Bucket")) == [params[1]]
    put = [n for n in ast.walk(function) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "put_if"]
    return len(put) == 1 and names(keywords.get("Bucket")) == names(put[0].args[1]) and \
        names(keywords.get("Key")) == names(put[0].args[2]) and None not in names(put[0].args[2])


def unguarded_mutations(trees: dict[str, Any]) -> list[str]:
    """Each mutation of GUARDED in alertx.cli, named as an attribute (``ec2.delete_tags``) or
    looked up by ``getattr``, whose statement doesn't come right after a statement that is only
    the call of a gate method that may guard it, or assigns what it answers, or whose own
    statement makes another call: no read or write can come between them. That includes a call
    that makes the mutation's client: bind it before the gate method. What runs inside the gate
    method is the call matrix's (``CALL_READS``).
    A batch of version deletes names what its gate method answered. And each delete of
    STATE_DELETES anywhere but in its functions of ``alertx.cli.bucket``, or there naming other
    than ``scoped_delete`` allows."""
    import ast

    found = []
    for module, tree in trees.items():
        parents = {id(child): (node, field) for node in ast.walk(tree) for field, value in ast.iter_fields(node)
                   for child in (value if isinstance(value, list) else [value]) if isinstance(child, ast.AST)}
        for node in ast.walk(tree):
            name = node.attr if isinstance(node, ast.Attribute) else node.value \
                if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
            if name in STATE_DELETES:
                function: Any = node
                while function is not None and not isinstance(function, ast.FunctionDef):
                    function = parents.get(id(function), (None,))[0]
                call = parents.get(id(node), (None,))[0]
                if module != "bucket" or function is None or function.name not in STATE_DELETES[name] \
                        or not isinstance(call, ast.Call) or not scoped_delete(function, call):
                    found.append(f"{module}:{getattr(node, 'lineno')}: {name}")
                continue
            if name not in GUARDED:
                continue
            statement, callee = node, node  # the mutation's call, and getattr's where it looks it up
            while not isinstance(statement, ast.stmt):
                statement = parents[id(statement)][0]
            while not (isinstance(parent := parents[id(callee)][0], ast.Call) and parent.func is callee):
                callee = parent
                if isinstance(callee, ast.stmt):
                    break
            mutation = parent if isinstance(parent, ast.Call) else None
            own = {id(mutation), id(callee)}
            reads = [n for n in ast.walk(statement) if isinstance(n, ast.Call) and id(n) not in own]
            outer, field = parents[id(statement)]
            siblings = getattr(outer, field)
            at = siblings.index(statement)
            match siblings[at - 1] if at else None:
                case ast.Expr(value=ast.Call(func=ast.Attribute(attr=gate))) | \
                        ast.Assign(value=ast.Call(func=ast.Attribute(attr=gate))) if gate in GUARDED[name] and not reads \
                        and answered(siblings[at - 1], name, mutation):
                    continue
            found.append(f"{module}:{getattr(node, 'lineno')}: {name}")
    return sorted(found, key=lambda f: (f.split(":")[0], int(f.split(":")[1])))


def test_teardown_makes_each_mutation_right_after_its_gate_method() -> None:
    """Every Cancel, DeleteTags, fence and restore write, batch of version deletes and
    DeleteBucket in alertx.cli is the statement right after its gate method's call (ADR 0015),
    and the state's objects are deleted only through the bucket's guarded or conditional
    deletes: one added anywhere else fails here."""
    assert unguarded_mutations(cli_trees()) == []
    assert unguarded_mutations({"added": __import__("ast").parse(
        "def f(ec2, gate):\n    gate.before_cancel(1, 2, ec2)\n    ec2.describe_capacity_reservations()\n"
        "    ec2.cancel_capacity_reservation(CapacityReservationId='cr-1')\n"
        "    getattr(ec2, 'delete_tags')(Resources=[])\n    gate.before_restore_write()\n"
        "    ec2.delete_tags(Resources=[])\n    tags = gate.before_handover(1, 2, ec2)\n"
        "    ec2.delete_tags(Resources=[], Tags=tags)\n")}) == [
        "added:4: cancel_capacity_reservation", "added:5: delete_tags", "added:7: delete_tags"]
    # A call inside the mutation's own statement runs after the gate, whatever its name: a receiver
    # that makes a client may read first (a region property, a reader's client), so bind it before.
    assert unguarded_mutations({"nested": __import__("ast").parse(
        "def f(self, ec2, region, id_):\n    self.gate.before_cancel(id_, region, ec2)\n"
        "    ec2.cancel_capacity_reservation(\n"
        "        CapacityReservationId=self.reads.reservation(region, id_, ec2)['CapacityReservationId'])\n"
        "    self.gate.before_cancel(id_, region, ec2)\n"
        "    self.client('ec2', region).cancel_capacity_reservation(CapacityReservationId=id_)\n"
        "    self.gate.before_restore_write()\n"
        "    self.client('scheduler', self.reads.region(id_)).update_schedule(State='ENABLED')\n"
        "    self.gate.before_restore_write()\n"
        "    self.reads.functions().put_function_concurrency(FunctionName=id_)\n"
        "    self.gate.before_cancel(id_, region, ec2)\n"
        "    self.reads.client('ec2').cancel_capacity_reservation(CapacityReservationId=id_)\n"
        "    scheduler = self.client('scheduler')\n    self.gate.before_restore_write()\n"
        "    scheduler.update_schedule(State='ENABLED')\n")}) == [
        "nested:3: cancel_capacity_reservation", "nested:6: cancel_capacity_reservation",
        "nested:8: update_schedule", "nested:10: put_function_concurrency", "nested:12: cancel_capacity_reservation"]
    # The state bucket: a delete of its objects, versions or itself added outside the gate's guard.
    assert unguarded_mutations({"teardown": __import__("ast").parse(
        "def g(s3, gate, state, batch):\n    allowed = gate.before_version_batch(state, batch, held=True)\n"
        "    bucket.delete_batch(s3, 'b', allowed)\n    bucket.delete_batch(s3, 'b', batch)\n"
        "    s3.delete_objects(Bucket='b', Delete={'Objects': batch})\n    s3.delete_object(Bucket='b', Key='k')\n"
        "    gate.before_version_batch(state, batch, held=False)\n    s3.delete_bucket(Bucket='b')\n"
        "    gate.before_delete_bucket(state)\n    s3.delete_bucket(Bucket='b')\n"),
        "bucket": __import__("ast").parse(
        "def delete_batch(s3, bucket, batch):\n    s3.delete_objects(Bucket=bucket, Delete={'Objects': batch})\n"
        "def delete_versions(s3, bucket, prefix):\n    s3.delete_objects(Bucket=bucket, Delete={'Objects': []})\n")}) == [
        "bucket:4: delete_objects", "teardown:4: delete_batch", "teardown:5: delete_objects",
        "teardown:6: delete_object", "teardown:8: delete_bucket"]
    # The gate's answer, not the batch it was asked about; the allowed helpers, only on what they hold.
    assert unguarded_mutations({"teardown": __import__("ast").parse(
        "def g(s3, gate, state, batch):\n    allowed = gate.before_version_batch(state, batch, held=True)\n"
        "    bucket.delete_batch(s3, 'b', batch)\n"
        "    allowed, enabled = gate.before_version_batch(state, batch, held=True)\n"
        "    bucket.delete_batch(s3, 'b', allowed)\n"),
        "bucket": __import__("ast").parse(
        "def deploy_lock(s3, bucket, name):\n    key = f'{name}/deploy.lock'\n    put_if(s3, bucket, key, b'', None)\n"
        "    s3.delete_object(Bucket=bucket, Key=f'{name}/stack.json')\n    s3.delete_object(Bucket=bucket, Key=key)\n"
        "def delete_if(s3, bucket, key, etag):\n    s3.meta.events.register('before-sign.s3.DeleteObject', print)\n"
        "    s3.delete_object(Bucket=bucket, Key=key)\n")}) == [
        "bucket:4: delete_object", "bucket:8: delete_object", "teardown:3: delete_batch"]
    # delete_if as it is, but its handler that signs If-Match never registered (or another one is):
    # the delete goes unconditional (codex round 2).
    signed = ("def delete_if(s3, bucket, key, etag):\n    def conditional(request, **_):\n"
              "        request.headers['If-Match'] = etag\n    event = 'before-sign.s3.DeleteObject'\n"
              "    {register}\n    s3.delete_object(Bucket=bucket, Key=key)\n")
    assert unguarded_mutations({"bucket": __import__("ast").parse(signed.format(
        register="s3.meta.events.register(event, conditional)"))}) == []
    for register in ("pass", "s3.meta.events.register(event, print)",
                     "s3.meta.events.register('before-sign.s3.PutObject', conditional)",
                     "s3.meta.events.unregister(event, conditional)"):
        assert unguarded_mutations({"bucket": __import__("ast").parse(signed.format(register=register))}) == [
            "bucket:6: delete_object"], register


def test_gate_owns_only_immutable_evidence_and_narrow_dependencies() -> None:
    from dataclasses import fields
    from alertx.cli.gate import EvidenceSnapshot, Gate

    assert "run" not in {f.name for f in fields(Gate)}
    evidence = {f.name for f in fields(EvidenceSnapshot)}
    assert {"lock_etag", "table_names", "config_present"} <= evidence
    assert "lock_nonce" not in evidence

    names = {"config_table_name": "alertx-config"}
    config = {"arn": "original"}
    excluded = {"request": "training"}
    snapshot = EvidenceSnapshot((), (excluded,), "etag", names, {"config_table_name": config}, True, 1, None, False)
    names.clear()
    config.clear()
    excluded.clear()
    assert snapshot.table_names == {"config_table_name": "alertx-config"}
    assert snapshot.tables == {"config_table_name": {"arn": "original"}}
    assert snapshot.left_out == ({"request": "training"},)
