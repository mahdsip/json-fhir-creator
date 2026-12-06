variable "aws_region" {
  description = "Region of the Bedrock inference profile."
  type        = string
  default     = "eu-central-1"
}

variable "model_id" {
  description = "Foundation model invoked through the regional (EU) inference profile."
  type        = string
  default     = "anthropic.claude-haiku-4-5-20251001-v1:0"
}

variable "inference_prefix" {
  description = "Cross-region inference profile prefix (eu. keeps processing inside EU regions)."
  type        = string
  default     = "eu."
}

variable "user_name" {
  description = "IAM user for the unattended weekly run on the workstation."
  type        = string
  default     = "salud-fhir-extractor"
}
