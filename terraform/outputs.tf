output "user_name" {
  value = aws_iam_user.extractor.name
}

output "inference_profile_id" {
  value = "${var.inference_prefix}${var.model_id}"
}
