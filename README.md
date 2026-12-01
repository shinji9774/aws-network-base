# aws-network-base

複数のプロジェクトで共有する AWS のネットワーク基盤です。VPC とインターネットゲートウェイ（IGW）には、リージョンごとのサービスクオータがあります。そのため、プロジェクトごとには作らず、このスタックが持つ 1 組を共有します。

## 構成

- VPC 1 つ（既定は 10.0.0.0/16）
- IGW 1 つと、全宛先（0.0.0.0/0）を IGW へ向けるルートテーブル 1 つ
- CIDR Allocator: 利用側スタックのカスタムリソースから呼ばれ、VPC 内で空いている /24 を 2 つ返す Lambda

サブネット、NAT ゲートウェイ、セキュリティグループは作りません。これらは利用側スタックが自分で作ります。

## 前提

- 利用側スタックと同じ AWS アカウント・同じリージョンに配備する（Export とカスタムリソースは、アカウントやリージョンをまたげません）
- AWS CLI と、IAM ロールを作れる権限

## 配備

```sh
aws cloudformation deploy \
  --region ap-northeast-1 \
  --stack-name aws-network-base \
  --template-file cfn/network.yaml \
  --capabilities CAPABILITY_IAM
```

- スタック名は `aws-network-base` にしてください。利用側のパラメータ `NetworkStackName` の既定値がこの名前です。
- VPC のアドレス範囲を変えるときは、`--parameter-overrides VpcCidrBlock=10.1.0.0/16` を付けます（/16〜/23）。利用側スタックが参加した後は変えられません。

## 公開値

| Export 名 | 値 |
|---|---|
| `<スタック名>-VpcId` | VPC の ID |
| `<スタック名>-PublicRouteTableId` | 0.0.0.0/0 を IGW へ向けるルートテーブルの ID |
| `<スタック名>-SubnetCidrAllocatorArn` | CIDR Allocator の Lambda の ARN（カスタムリソースの ServiceToken） |

利用側スタックが Import している間は、これらの値を変える更新や消す更新を CloudFormation が拒否します。VPC・ルートテーブル・Lambda を置き換える変更はできません。

## 利用側テンプレートの書き方

パラメータ `NetworkStackName` を 1 つ足し、サブネット 2 つと SG を共有 VPC の中に作ります。CIDR は CIDR Allocator が割り当てるので、指定は要りません。

```yaml
Parameters:
  NetworkStackName:
    Type: String
    Default: aws-network-base
    Description: Stack name of the shared network (aws-network-base)

Resources:
  # 共有 VPC で空いている /24 を 2 つ受け取る
  SubnetCidrs:
    Type: Custom::SubnetCidrAllocation
    Properties:
      ServiceToken:
        Fn::ImportValue: !Sub "${NetworkStackName}-SubnetCidrAllocatorArn"
      VpcId:
        Fn::ImportValue: !Sub "${NetworkStackName}-VpcId"

  SubnetA:
    Type: AWS::EC2::Subnet
    Properties:
      VpcId:
        Fn::ImportValue: !Sub "${NetworkStackName}-VpcId"
      CidrBlock: !GetAtt SubnetCidrs.CidrA
      AvailabilityZone: !Select [0, !GetAZs ""]

  SubnetB:
    Type: AWS::EC2::Subnet
    Properties:
      VpcId:
        Fn::ImportValue: !Sub "${NetworkStackName}-VpcId"
      CidrBlock: !GetAtt SubnetCidrs.CidrB
      AvailabilityZone: !Select [1, !GetAZs ""]

  SubnetARouteTableAssociation:
    Type: AWS::EC2::SubnetRouteTableAssociation
    Properties:
      SubnetId: !Ref SubnetA
      RouteTableId:
        Fn::ImportValue: !Sub "${NetworkStackName}-PublicRouteTableId"

  SubnetBRouteTableAssociation:
    Type: AWS::EC2::SubnetRouteTableAssociation
    Properties:
      SubnetId: !Ref SubnetB
      RouteTableId:
        Fn::ImportValue: !Sub "${NetworkStackName}-PublicRouteTableId"

  # 受信ルールは各プロジェクトが決める
  TaskSecurityGroup:
    Type: AWS::EC2::SecurityGroup
    Properties:
      GroupDescription: task security group
      VpcId:
        Fn::ImportValue: !Sub "${NetworkStackName}-VpcId"
      SecurityGroupEgress:
        - IpProtocol: "-1"
          CidrIp: 0.0.0.0/0
```

注意点:

- `!ImportValue` の短縮形の中に、`!Sub` の短縮形は書けません。`Fn::ImportValue: !Sub "..."` の形で書きます。
- 割り当ては /24 を 2 つで固定です。大きさと個数は指定できません。割り当て先は VPC のプライマリ CIDR だけです。
- 割り当てた値は、スタックを更新しても変わりません。`NetworkStackName` を変えて参照先の VPC が変わると、CIDR を選び直し、サブネットごと作り直します。
- サブネットは、`!GetAZs ""` の 1 番目と 2 番目の AZ に置きます。
- NAT がないので、タスク（Fargate など）はパブリック IP を付けて起動します。
- 2 つのスタックを同時に作成すると、同じ CIDR が割り当てられ、後からサブネットを作る側が失敗することがあります。その場合は、ロールバックを待ってから作成し直してください。
- 空いている /24 が 2 つ未満のときは、カスタムリソースが `not enough free /24 blocks in <VPC ID>: need 2, found <n>` で失敗します。
- 名前が `NetworkStackName` のスタックがないと、`No export named ...` で配備に失敗します。
- スタックを作成・更新する IAM プリンシパル（スタックにサービスロールを指定した場合はそのロール）には、Allocator 関数（Export `<NetworkStackName>-SubnetCidrAllocatorArn` が指す関数）に対する `lambda:InvokeFunction` の権限が必要。

## 専用 VPC を持つ既存スタックからの移行

変更セットを 1 回実行するだけで移れます。

1. このスタックを配備します（「配備」を参照）。
2. 既存のテンプレートから、VPC、IGW、VPCGatewayAttachment、ルートテーブル、ルートを消します。サブネット、ルートテーブルの関連付け、SG は、上の書き方に書き換えます。論理 ID は変えません（置換として扱われ、新しい VPC の中に作り直されます）。
3. 変更セットを作り、次の 2 点を確認します。
   - サブネットと SG が `Replacement: True` の Modify になっていること
   - 旧 VPC、IGW、ルートテーブル、ルートが Remove になっていること
4. その VPC の中でタスク（ENI を持つもの）が動いていないことを確認してから、変更セットを実行します。更新中に起動したタスクは失敗することがあります。サブネットと SG が切り替わる途中だからです。
5. 実行後に、旧 VPC が消えたことを確認します: `aws ec2 describe-vpcs --filters Name=cidr,Values=<旧 VPC の CIDR>`

### 旧リソースが残ったとき

後片付けで旧リソースの削除に失敗しても、スタックは `UPDATE_COMPLETE` になり、旧リソースは残ります。多くの場合、原因は ENI が残っていることです。その場合は、次の順に手で削除します。

```sh
aws ec2 describe-network-interfaces --filters Name=vpc-id,Values=<旧 VPC ID> --query 'NetworkInterfaces[].NetworkInterfaceId'
aws ec2 delete-network-interface --network-interface-id <ENI ID>
aws ec2 delete-subnet --subnet-id <旧サブネット ID>
aws ec2 delete-security-group --group-id <旧 SG ID>
aws ec2 detach-internet-gateway --internet-gateway-id <旧 IGW ID> --vpc-id <旧 VPC ID>
aws ec2 delete-internet-gateway --internet-gateway-id <旧 IGW ID>
aws ec2 delete-route-table --route-table-id <旧ルートテーブル ID>
aws ec2 delete-vpc --vpc-id <旧 VPC ID>
```

## 開発

- `make test`: CIDR Allocator のテストを実行します（Docker の uv イメージの中で動きます）。
- `make lint`: `cfn/*.yaml` を cfn-lint で検査します。
- pre-commit: `pre-commit install` を実行すると、コミットのたびに cfn-lint が走ります。
- cfn-lint・pytest の版は `uv.lock` で固定していて、更新は `uv lock --upgrade-package cfn-lint` で行います。
- pre-commit のフックは、ホストに uv が入っている前提で動きます。
- CI（GitHub Actions）は、push と PR のたびに `make test` と `make lint` を実行します。配備は自動化していません。
- Lambda のコードは、`cfn/network.yaml` の `Code.ZipFile` に直接書いています（4096 文字まで）。テストはここからコードを読み出し、fake の EC2 と fake の cfnresponse を使って検証します。
