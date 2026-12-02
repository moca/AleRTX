# The Lambda package: only our alertx code. boto3 comes from the Lambda runtime, and the
# test-only fault layer (aws_faults.py) stays out.

locals {
  source_dir = "${path.module}/../src"
  package_files = sort([
    for f in fileset("${local.source_dir}/alertx", "*.py") : "alertx/${f}"
    if f != "aws_faults.py"
  ])
}

data "archive_file" "package" {
  type        = "zip"
  output_path = "${path.root}/.build/${var.name}-cycle.zip"

  dynamic "source" {
    for_each = local.package_files
    content {
      filename = source.value
      content  = file("${local.source_dir}/${source.value}")
    }
  }
}
