# 重构前（v1）：资源直接挂在根模块。
# terraform_data 为内置提供者（terraform.io/builtin/terraform），无需联网即可 init/apply，
# 适合作为状态迁移的演示样例。
terraform {
  required_version = ">= 1.4.0"
}

resource "terraform_data" "web" {
  input = "web-v1"
}

resource "terraform_data" "db" {
  input = "db-v1"
  # 让状态里带上 dependencies，验证迁移时依赖地址会被一并改对
  depends_on = [terraform_data.web]
}

resource "terraform_data" "legacy_settings" {
  input = "legacy"
}

output "web_id" {
  value = terraform_data.web.id
}

output "db_id" {
  value = terraform_data.db.id
}

output "settings_id" {
  value = terraform_data.legacy_settings.id
}
