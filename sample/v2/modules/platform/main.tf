variable "web_input" {
  type = string
}

variable "db_input" {
  type = string
}

resource "terraform_data" "web" {
  input = var.web_input
}

resource "terraform_data" "db" {
  input      = var.db_input
  depends_on = [terraform_data.web]
}

output "web_id" {
  value = terraform_data.web.id
}

output "db_id" {
  value = terraform_data.db.id
}
