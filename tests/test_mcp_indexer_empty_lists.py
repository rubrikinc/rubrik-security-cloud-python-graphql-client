"""mcp_indexer on definitions with empty AST lists.

graphql-core 3.3 sets an empty list on an AST node (a field with no
arguments, for example) to None; earlier versions use an empty list.
The index must build with both. The tests set the empty lists to None
themselves, so they check the None case on any installed graphql-core.
"""

import pytest
from graphql import parse
from graphql.language import ast

import rsc.mcp_indexer as indexer
from rsc.mcp_indexer import build_operations_index, build_types_index

SDL = '''
type Query {
  "The deployed version."
  deploymentVersion: String!
  cluster(id: String!): Cluster
}

type Mutation {
  ping: Boolean
}

type Cluster {
  id: String!
}

input Empty

enum Nothing

union Neither
'''


def _parse_with_none_lists(source, *args, **kwargs):
    """Parse, then set every empty AST list to None, as graphql-core 3.3 does."""
    doc = parse(source, *args, **kwargs)

    def walk(node):
        for key in node.keys:
            value = getattr(node, key, None)
            if isinstance(value, (list, tuple)):
                if not value:
                    setattr(node, key, None)
                else:
                    for item in value:
                        if isinstance(item, ast.Node):
                            walk(item)
            elif isinstance(value, ast.Node):
                walk(value)

    walk(doc)
    return doc


@pytest.fixture(params=["installed", "none-lists"])
def parser(request, monkeypatch):
    if request.param == "none-lists":
        monkeypatch.setattr(indexer, "gql_parse", _parse_with_none_lists)


def test_none_lists_fixture_sets_none():
    doc = _parse_with_none_lists(SDL)
    query = doc.definitions[0]
    assert query.fields[0].arguments is None


def test_operation_without_arguments(parser):
    ops = build_operations_index(SDL)
    assert ops["queries"]["deploymentVersion"]["args"] == {}
    assert ops["queries"]["deploymentVersion"]["return_type"] == "String!"
    assert ops["queries"]["cluster"]["args"]["id"]["type"] == "String!"
    assert ops["mutations"]["ping"]["args"] == {}


def test_types_index_builds(parser):
    types = build_types_index(SDL)
    assert types["Cluster"]["fields"]["id"]["type"] == "String!"
    assert types["Empty"]["fields"] == {}
    assert types["Nothing"]["values"] == []
    assert types["Neither"]["types"] == []
