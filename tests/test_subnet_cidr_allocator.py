"""SubnetCidrAllocator の仕様。

VPC の CIDR と既存サブネットから、割り当てる /24 を先頭から 2 つ選ぶこと、
カスタムリソースの要求の種類ごとに CloudFormation へ 1 回だけ応答することを示す。
"""

import pytest

# CloudFormation の Code.ZipFile に書ける文字数の上限
ZIPFILE_MAX_CHARACTERS = 4096


def success(cidr_a: str, cidr_b: str) -> dict:
    """成功時の応答。PhysicalResourceId は契約で "<CidrA>,<CidrB>" と決めている。"""
    return {
        "status": "SUCCESS",
        "physical_resource_id": f"{cidr_a},{cidr_b}",
        "data": {"CidrA": cidr_a, "CidrB": cidr_b},
        "reason": None,
    }


def failure(reason: str, physical_resource_id: str) -> dict:
    return {"status": "FAILED", "physical_resource_id": physical_resource_id, "data": {}, "reason": reason}


# ---- select_free_cidrs ----


def test_select_free_cidrs_empty_vpc_returns_first_two_blocks(allocator):
    # 条件: サブネットが 1 つもない /16 の VPC
    # 期待: 先頭から 2 つの /24 を返す（2.1, 2.2, 2.8）
    vpc_cidr = "10.0.0.0/16"

    cidrs = allocator.module.select_free_cidrs(vpc_cidr, [])

    assert cidrs == ["10.0.0.0/24", "10.0.1.0/24"]


def test_select_free_cidrs_gap_between_used_blocks_fills_gap_first(allocator):
    # 条件: 1 番目と 3 番目の /24 が使用中で、2 番目が空いている
    # 期待: 空いている 2 番目を先に使い、次に 4 番目を返す（2.2）
    vpc_cidr = "10.0.0.0/16"
    used_cidrs = ["10.0.0.0/24", "10.0.2.0/24"]

    cidrs = allocator.module.select_free_cidrs(vpc_cidr, used_cidrs)

    assert cidrs == ["10.0.1.0/24", "10.0.3.0/24"]


def test_select_free_cidrs_differently_sized_subnets_skips_overlapping_blocks(allocator):
    # 条件: /25（10.0.0.128/25 は 1 番目の /24 の後半）と /23（3・4 番目の /24 を覆う）が使用中
    # 期待: どちらとも重ならない 2 番目と 5 番目を返す（2.1）
    vpc_cidr = "10.0.0.0/16"
    used_cidrs = ["10.0.0.128/25", "10.0.2.0/23"]

    cidrs = allocator.module.select_free_cidrs(vpc_cidr, used_cidrs)

    assert cidrs == ["10.0.1.0/24", "10.0.4.0/24"]


def test_select_free_cidrs_only_one_free_block_raises_exhausted_with_found_count(allocator):
    # 条件: /23 の VPC（/24 が 2 つ分）の前半がすでに使われている
    # 期待: CidrExhaustedError になり、見つかった空きの数 1 を持つ（2.5）
    vpc_cidr = "10.0.0.0/23"
    used_cidrs = ["10.0.0.0/24"]

    with pytest.raises(allocator.module.CidrExhaustedError) as raised:
        allocator.module.select_free_cidrs(vpc_cidr, used_cidrs)

    assert raised.value.found == 1


# ---- handler ----


def test_handler_create_returns_cidrs_as_physical_id_and_data(allocator):
    # 条件: 先頭の /24 が 2 つ使われた VPC で Create を受ける
    #       （fake の paginator は 1 ページに 1 サブネットなので、全ページを読まないと重なる値を返してしまう）
    # 期待: 次の 2 つを PhysicalResourceId と Data で返し、応答はちょうど 1 回（2.1, 2.6）
    allocator.ec2.add_vpc("vpc-a", "10.0.0.0/16", ["10.0.0.0/24", "10.0.1.0/24"])

    responses = allocator.create("vpc-a")

    assert responses == [success("10.0.2.0/24", "10.0.3.0/24")]


def test_handler_update_in_same_vpc_returns_cidrs_allocated_at_create(allocator):
    # 条件: Create で割り当てた後、そのサブネット 2 つと別スタックのサブネットが VPC に増えた状態で、同じ VpcId の Update を受ける
    # 期待: Create のときと同じ 2 つを返す（2.3）
    allocator.ec2.add_vpc("vpc-a", "10.0.0.0/16")
    [created] = allocator.create("vpc-a")
    for cidr in ["10.0.0.0/24", "10.0.1.0/24", "10.0.2.0/24"]:
        allocator.ec2.add_subnet("vpc-a", cidr)

    responses = allocator.update(created["physical_resource_id"], old_vpc_id="vpc-a", new_vpc_id="vpc-a")

    assert responses == [success("10.0.0.0/24", "10.0.1.0/24")]


def test_handler_update_with_new_vpc_allocates_in_new_vpc(allocator):
    # 条件: vpc-a で割り当て済みのリソースが、先頭の /24 が使用中の vpc-b へ参照先を変える Update を受ける
    # 期待: vpc-b の空きから選び直す（PhysicalResourceId が変わり、CloudFormation は置換として扱う）
    allocator.ec2.add_vpc("vpc-a", "10.0.0.0/16", ["10.0.0.0/24", "10.0.1.0/24"])
    allocator.ec2.add_vpc("vpc-b", "10.1.0.0/16", ["10.1.0.0/24"])

    responses = allocator.update("10.0.0.0/24,10.0.1.0/24", old_vpc_id="vpc-a", new_vpc_id="vpc-b")

    assert responses == [success("10.1.1.0/24", "10.1.2.0/24")]


def test_handler_delete_returns_received_physical_id_without_calling_ec2(allocator):
    # 条件: EC2 を呼べば失敗する状態で Delete を受ける
    # 期待: EC2 を呼ばず、受け取った PhysicalResourceId で SUCCESS を返す（2.4）
    allocator.ec2.fail_with(RuntimeError("EC2 must not be called on Delete"))

    responses = allocator.delete("10.0.0.0/24,10.0.1.0/24", vpc_id="vpc-a")

    assert responses == [
        {"status": "SUCCESS", "physical_resource_id": "10.0.0.0/24,10.0.1.0/24", "data": {}, "reason": None}
    ]


def test_handler_create_without_enough_free_blocks_fails_with_counts(allocator):
    # 条件: /23 の VPC の前半が使用中で、空きの /24 が 1 つしかない状態で Create を受ける
    # 期待: FAILED を返し、Reason に VPC ID・必要数・見つかった数を入れる（2.5）
    allocator.ec2.add_vpc("vpc-a", "10.0.0.0/23", ["10.0.0.0/24"])

    responses = allocator.create("vpc-a")

    assert responses == [failure("not enough free /24 blocks in vpc-a: need 2, found 1", allocator.log_stream_name)]


def test_handler_ec2_error_fails_with_error_message(allocator):
    # 条件: EC2 の API が例外を投げる状態で Create を受ける
    # 期待: 応答を返さずに終わらず、FAILED と例外の型・内容を返す（2.6）
    allocator.ec2.add_vpc("vpc-a", "10.0.0.0/16")
    allocator.ec2.fail_with(RuntimeError("Rate exceeded"))

    responses = allocator.create("vpc-a")

    assert responses == [failure("RuntimeError: Rate exceeded", allocator.log_stream_name)]


def test_handler_update_ec2_error_fails_with_previous_physical_id(allocator):
    # 条件: vpc-a で割り当て済みのリソースが vpc-b へ参照先を変える Update を受け、EC2 の API が例外を投げる
    # 期待: FAILED を返し、PhysicalResourceId は受け取った旧い値のまま、Reason に例外の型・内容を入れる
    allocator.ec2.add_vpc("vpc-a", "10.0.0.0/16", ["10.0.0.0/24", "10.0.1.0/24"])
    allocator.ec2.add_vpc("vpc-b", "10.1.0.0/16")
    allocator.ec2.fail_with(RuntimeError("Rate exceeded"))

    responses = allocator.update("10.0.0.0/24,10.0.1.0/24", old_vpc_id="vpc-a", new_vpc_id="vpc-b")

    assert responses == [failure("RuntimeError: Rate exceeded", "10.0.0.0/24,10.0.1.0/24")]


# ---- テンプレートへの埋め込み ----


def test_allocator_source_fits_zipfile_limit(allocator):
    # 条件: cfn/network.yaml の Code.ZipFile に書いた Lambda のコード
    # 期待: CloudFormation の上限 4096 文字以内に収まる（超えると配備に失敗する）
    source = allocator.source

    length = len(source)

    assert length <= ZIPFILE_MAX_CHARACTERS
