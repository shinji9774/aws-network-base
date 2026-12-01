"""CIDR Allocator のテストハーネス。

cfn/network.yaml の Code.ZipFile にあるコードを読み出し、fake の boto3 と cfnresponse を
差し込んだうえで Lambda の index モジュールとして読み込む。AWS には接続しない。
"""

import sys
import types
from collections.abc import Iterable
from pathlib import Path

import pytest
import yaml

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "cfn" / "network.yaml"
ALLOCATOR_LOGICAL_ID = "SubnetCidrAllocatorFunction"
SERVICE_TOKEN = "arn:aws:lambda:ap-northeast-1:123456789012:function:fake-allocator"
LOG_STREAM_NAME = "fake-log-stream"
VPC_ID_FILTER_NAME = "vpc-id"
SUBNETS_OPERATION = "describe_subnets"
EC2_SERVICE_NAME = "ec2"


class _CloudFormationLoader(yaml.SafeLoader):
    """!Ref や !Sub などの短縮形タグを、タグを外した値として読む。"""


def _construct_tagged(loader, _tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_CloudFormationLoader.add_multi_constructor("!", _construct_tagged)


def load_allocator_source() -> str:
    template = yaml.load(TEMPLATE_PATH.read_text(encoding="utf-8"), Loader=_CloudFormationLoader)
    return template["Resources"][ALLOCATOR_LOGICAL_ID]["Properties"]["Code"]["ZipFile"]


class FakeEc2:
    """CIDR Allocator が使う DescribeVpcs と、DescribeSubnets の paginator だけを持つ EC2 の fake。

    paginator は 1 ページに 1 サブネットずつ返す。全ページを読まないと、使用中の CIDR を取りこぼす。
    """

    def __init__(self) -> None:
        self._vpc_cidrs: dict[str, str] = {}
        self._subnet_cidrs: dict[str, list[str]] = {}
        self._error: Exception | None = None

    def add_vpc(self, vpc_id: str, cidr: str, subnet_cidrs: Iterable[str] = ()) -> None:
        self._vpc_cidrs[vpc_id] = cidr
        self._subnet_cidrs[vpc_id] = list(subnet_cidrs)

    def add_subnet(self, vpc_id: str, cidr: str) -> None:
        self._subnet_cidrs[vpc_id].append(cidr)

    def fail_with(self, error: Exception) -> None:
        self._error = error

    def describe_vpcs(self, VpcIds: list[str]) -> dict:  # noqa: N803 — boto3 の引数名に合わせる
        self._raise_if_failing()
        return {"Vpcs": [{"VpcId": vpc_id, "CidrBlock": self._vpc_cidrs[vpc_id]} for vpc_id in VpcIds]}

    def get_paginator(self, operation_name: str) -> "_FakeSubnetPaginator":
        if operation_name != SUBNETS_OPERATION:
            raise NotImplementedError(operation_name)
        return _FakeSubnetPaginator(self)

    def subnet_pages(self, vpc_id: str) -> list[dict]:
        self._raise_if_failing()
        cidrs = self._subnet_cidrs[vpc_id]
        if not cidrs:
            return [{"Subnets": []}]
        return [{"Subnets": [{"CidrBlock": cidr}]} for cidr in cidrs]

    def _raise_if_failing(self) -> None:
        if self._error is not None:
            raise self._error


class _FakeSubnetPaginator:
    def __init__(self, ec2: FakeEc2) -> None:
        self._ec2 = ec2

    def paginate(self, Filters: list[dict]):  # noqa: N803 — boto3 の引数名に合わせる
        (vpc_id,) = next(f["Values"] for f in Filters if f["Name"] == VPC_ID_FILTER_NAME)
        return iter(self._ec2.subnet_pages(vpc_id))


def _fake_boto3(ec2: FakeEc2) -> types.ModuleType:
    module = types.ModuleType("boto3")

    def client(service_name: str) -> FakeEc2:
        if service_name != EC2_SERVICE_NAME:
            raise NotImplementedError(service_name)
        return ec2

    module.client = client
    return module


def _fake_cfnresponse(responses: list[dict]) -> types.ModuleType:
    """本物の cfnresponse.send と同じ引数を受け、送るはずだった応答を responses に記録する。"""
    module = types.ModuleType("cfnresponse")
    module.SUCCESS = "SUCCESS"
    module.FAILED = "FAILED"

    def send(event, context, responseStatus, responseData, physicalResourceId=None, noEcho=False, reason=None):  # noqa: N803
        responses.append(
            {
                "status": responseStatus,
                # 本物は physicalResourceId がなければログストリーム名を使う
                "physical_resource_id": physicalResourceId or context.log_stream_name,
                "data": responseData,
                "reason": reason,
            }
        )

    module.send = send
    return module


class AllocatorHarness:
    """CloudFormation の代わりにカスタムリソースの要求を送り、その呼び出しで送られた応答の一覧を返す。"""

    log_stream_name = LOG_STREAM_NAME

    def __init__(self, module: types.ModuleType, ec2: FakeEc2, responses: list[dict], source: str) -> None:
        self.module = module
        self.ec2 = ec2
        self.source = source
        self._responses = responses
        self._context = types.SimpleNamespace(log_stream_name=LOG_STREAM_NAME)

    def create(self, vpc_id: str) -> list[dict]:
        return self._invoke({"RequestType": "Create", "ResourceProperties": _properties(vpc_id)})

    def update(self, physical_resource_id: str, old_vpc_id: str, new_vpc_id: str) -> list[dict]:
        return self._invoke(
            {
                "RequestType": "Update",
                "PhysicalResourceId": physical_resource_id,
                "ResourceProperties": _properties(new_vpc_id),
                "OldResourceProperties": _properties(old_vpc_id),
            }
        )

    def delete(self, physical_resource_id: str, vpc_id: str) -> list[dict]:
        return self._invoke(
            {
                "RequestType": "Delete",
                "PhysicalResourceId": physical_resource_id,
                "ResourceProperties": _properties(vpc_id),
            }
        )

    def _invoke(self, event: dict) -> list[dict]:
        self._responses.clear()
        self.module.handler(event, self._context)
        return list(self._responses)


def _properties(vpc_id: str) -> dict:
    return {"ServiceToken": SERVICE_TOKEN, "VpcId": vpc_id}


@pytest.fixture
def allocator(monkeypatch) -> AllocatorHarness:
    ec2 = FakeEc2()
    responses: list[dict] = []
    monkeypatch.setitem(sys.modules, "boto3", _fake_boto3(ec2))
    monkeypatch.setitem(sys.modules, "cfnresponse", _fake_cfnresponse(responses))
    source = load_allocator_source()
    module = types.ModuleType("index")
    exec(compile(source, "index.py", "exec"), module.__dict__)  # noqa: S102 — テンプレート内の Lambda コードを読み込む
    return AllocatorHarness(module, ec2, responses, source)
