# GitHub Actions로 백엔드 EC2 배포

PR과 `main` 푸시에서 Python 3.12로 백엔드 테스트를 실행한다. `main`의 테스트가 통과하면
GitHub Actions가 OIDC로 임시 AWS 권한을 얻고 SSM Run Command로 해당 커밋을 EC2에 배포한다.
`main`의 Actions 화면에서 같은 파이프라인을 수동 실행할 수도 있다.

EC2가 공개 백엔드 저장소에서 소스를 받아 Docker 이미지를 빌드한다. 기존 PostgreSQL과 Caddy,
`.env`, Docker 볼륨을 그대로 사용하며 ECR과 SSH 인바운드 포트는 필요하지 않다.

## 1. EC2 확인

1. AWS Systems Manager의 관리형 노드에서 운영 EC2가 온라인 상태인지 확인한다. EC2 인스턴스 역할은 AWS 관리형 정책 `AmazonSSMManagedInstanceCore` 등 SSM Agent 권한을 가진다.
2. 운영 EC2의 Session Manager에서 `pwd`로 현재 `compose.prod.yml`과 `.env`가 있는 절대 경로를 확인한다.
3. 아래 명령으로 현재 Compose 프로젝트에 `backend`, `postgres`가 있는지 확인한다. `backend`는 컨테이너 안에서 8000 포트를 사용한다.

```bash
sudo docker compose --env-file .env -f compose.prod.yml ps
git --version
```

파이프라인은 기존에 백엔드가 올라간 서버에 적용한다. 배포 디렉터리와 그 안의 파일은 EC2 운영자만 수정할 수 있어야 한다.
EC2에서 GitHub, Docker 이미지 레지스트리, Python 패키지 저장소에 HTTPS로 접속할 수 있어야 한다.

## 2. GitHub Actions 전용 IAM 역할

AWS IAM에서 OIDC 공급자를 등록한다. 공급자 URL은 `https://token.actions.githubusercontent.com`, Audience는 `sts.amazonaws.com`이다.
계정에 이미 등록돼 있으면 기존 공급자를 사용한다.

**GitHub Actions가 맡는 역할**은 EC2 인스턴스 역할과 별도로 만든다. 신뢰 정책의 `<ACCOUNT_ID>`는 AWS 계정 번호로 바꾼다.
아래 정책은 `Yanggochi2/backend` 저장소의 `main`에서 실행되는 Actions에만 역할 인수를 허용한다.
이 저장소의 OIDC 주체는 조직 ID와 저장소 ID가 포함된 형식을 사용한다.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
          "token.actions.githubusercontent.com:sub": "repo:Yanggochi2@335314819/backend@1394407086:ref:refs/heads/main"
        }
      }
    }
  ]
}
```

역할에 아래 인라인 권한 정책을 붙인다. `<ACCOUNT_ID>`와 `<INSTANCE_ID>`를 실제 값으로 바꾸고, 서울 이외 리전이면 두 리전 값을 모두 변경한다.
`GetCommandInvocation`은 Systems Manager에서 리소스 단위 권한을 지원하지 않아 계정과 리전 범위 안의 호출 상태를 읽는 데 사용한다.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "ssm:SendCommand",
      "Resource": [
        "arn:aws:ssm:ap-northeast-2::document/AWS-RunShellScript",
        "arn:aws:ec2:ap-northeast-2:<ACCOUNT_ID>:instance/<INSTANCE_ID>"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "ssm:GetCommandInvocation",
      "Resource": "*",
      "Condition": {
        "StringEquals": {"aws:RequestedRegion": "ap-northeast-2"}
      }
    }
  ]
}
```

이 역할은 지정 EC2에서만 SSM 명령을 실행한다. `main` 브랜치의 푸시 권한과 워크플로 수정은 저장소 보호 규칙으로 관리한다.
장기 AWS 액세스 키를 GitHub에 저장할 필요가 없다.

## 3. GitHub 저장소 변수

`Yanggochi2/backend`의 **Settings → Secrets and variables → Actions → Variables**에 등록한다.
아래 값은 Repository variables에 넣는다. 운영 `.env`와 DB 비밀번호는 EC2에 둔다.

| 변수 | 값 |
| --- | --- |
| `AWS_DEPLOY_ROLE_ARN` | 2단계에서 생성한 GitHub Actions 역할의 ARN |
| `EC2_INSTANCE_ID` | 대상 EC2의 `i-...` 인스턴스 ID |
| `EC2_DEPLOY_DIR` | 1단계에서 확인한 `compose.prod.yml`과 `.env`가 있는 절대 경로 |
| `AWS_REGION` | 서울 외 리전을 쓰는 경우 지정. 기본값 `ap-northeast-2` |

등록 후 `main`에 워크플로를 병합하면 **Actions → Backend CI and EC2 deploy**에서 첫 실행을 확인할 수 있다.
수동 재실행은 **Run workflow → main**을 선택한다.

## 배포 확인과 복구

- EC2에서 가장 최신 `main`과 테스트를 통과한 커밋이 일치할 때만 교체한다. 진행 중인 배포는 취소하지 않고 EC2에서도 잠금으로 동시 교체를 막는다.
- 빌드 후 PostgreSQL 백업을 `<EC2_DEPLOY_DIR>/.ottugi-deploy/backups/`에 저장한다. 백업이 실패하면 컨테이너를 교체하지 않는다. 이 폴더와 Docker 빌드 캐시의 디스크 용량을 관리한다.
- Compose의 `backend`만 재생성한다. 새 컨테이너의 커밋 이미지, 내부 OpenAPI 응답과 PostgreSQL 연결을 검사한다. 정상 배포 후 기존 수동 배포와 같은 `ottugi-backend:latest` 태그도 갱신한다.
- 헬스 체크가 실패하면 `ottugi-backend:rollback`으로 직전 백엔드 이미지를 복구하고 Actions는 실패로 표시한다. DB는 자동으로 되감지 않는다. 새 버전에 이전 이미지와 호환되지 않는 DB 변경이 있다면 운영자가 백업과 복구 절차를 확인해야 한다.
- 현재 실행 중인 커밋은 EC2에서 아래 명령으로 확인한다.

```bash
container=$(sudo docker compose --env-file .env -f compose.prod.yml ps -q backend)
sudo docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$container"
```

공식 설정은 [GitHub Actions AWS OIDC](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws)와
[AWS Systems Manager Run Command](https://docs.aws.amazon.com/systems-manager/latest/userguide/run-command-setting-up.html)를 참고한다.
