# 重构后（v2）：web/db 收进 platform 模块，legacy_settings 改名为 settings。
# 期望的地址迁移批次：
#   terraform_data.web             -> module.platform.terraform_data.web
#   terraform_data.db              -> module.platform.terraform_data.db
#   terraform_data.legacy_settings -> terraform_data.settings
# 迁移完成后对本目录运行 terraform plan 应为 No changes（无重建）。
terraform {
  required_version = ">= 1.4.0"
}

module "platform" {
  source = "./modules/platform"

  web_input = "web-v1"
  db_input  = "db-v1"
}

resource "terraform_data" "settings" {
  input = "legacy"
}

output "web_id" {
  value = module.platform.web_id
}

output "db_id" {
  value = module.platform.db_id
}

output "settings_id" {
  value = terraform_data.settings.id
}
