# ---------------------------------------------------------------------------
# IAM user for the unattended weekly salud-fhir run.
#
# A scheduled job cannot renew an `aws login` / SSO session, so it gets its own
# user with the least privilege the extractor needs: Converse (bedrock:InvokeModel)
# on ONE inference profile, and the foundation model behind it only when it is
# reached through that profile, in EU regions.  It cannot read S3, the knowledge
# base or anything else.  The access key is created out of band
# (scripts/create_credentials.sh), never in Terraform state.
# ---------------------------------------------------------------------------
data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  profile_arn = "arn:${data.aws_partition.current.partition}:bedrock:${var.aws_region}:${data.aws_caller_identity.current.account_id}:inference-profile/${var.inference_prefix}${var.model_id}"
  fm_arn      = "arn:${data.aws_partition.current.partition}:bedrock:eu-*::foundation-model/${var.model_id}"
}

resource "aws_iam_user" "extractor" {
  name = var.user_name
  path = "/salud-fhir/"
}

resource "aws_iam_user_policy" "invoke_model" {
  name = "invoke-one-model-eu"
  user = aws_iam_user.extractor.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "InvokeInferenceProfile"
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModel"]
        Resource = [local.profile_arn]
      },
      {
        Sid       = "InvokeModelOnlyThroughProfile"
        Effect    = "Allow"
        Action    = ["bedrock:InvokeModel"]
        Resource  = [local.fm_arn]
        Condition = { StringEquals = { "bedrock:InferenceProfileArn" = local.profile_arn } }
      },
    ]
  })
}
