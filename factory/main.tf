terraform {
  required_version = ">= 1.11"

  required_providers {
    anthropic = {
      source  = "anthropics/anthropic"
      version = "~> 0.1.0"
    }
  }

  backend "s3" {
    bucket       = "nova-toll-tfstate-903859731897"
    key          = "nova-toll/factory/terraform.tfstate"
    region       = "us-east-1"
    use_lockfile = true
    encrypt      = true
    kms_key_id   = "alias/nova-toll-tfstate"
  }
}

variable "organization_id" {
  type = string
}

variable "workspace_id" {
  type = string
}

provider "anthropic" {
  organization_id = var.organization_id
  workspace_id    = var.workspace_id
}

locals {
  github_issue_tools = {
    worker = ["issue_read", "update_pull_request"]
    filer  = ["issue_read", "list_issues", "search_issues", "issue_write"]
  }

  agents = {
    worker = {
      name        = "tollchat-factory-worker"
      description = "Builds one TollChat issue on a branch for review, inferring intent where the issue leaves it open."
      effort      = "medium"
      web         = true
      github      = local.github_issue_tools.worker
    }
    reviewer = {
      name        = "tollchat-factory-reviewer"
      description = "Checks one factory branch against its issue and CLAUDE.md, and reports a verdict without changing anything."
      effort      = "medium"
      web         = false
      github      = []
    }
    chaos-lab-worker = {
      name        = "chaos-lab-factory-worker"
      description = "Builds one chaos-lab issue, a pipeline change over the Online Retail II dataset, on a branch for review."
      effort      = "medium"
      web         = true
      github      = local.github_issue_tools.worker
    }
    chaos-lab-reviewer = {
      name        = "chaos-lab-factory-reviewer"
      description = "Checks one chaos-lab factory branch against its issue, and reports a verdict without changing anything."
      effort      = "medium"
      web         = false
      github      = []
    }
    bug-finder = {
      name        = "factory-bug-finder"
      description = "Finds the root cause of one failed run from its failure record and files one GitHub issue that a factory worker can fix it from."
      effort      = "high"
      web         = false
      github      = local.github_issue_tools.filer
    }
    log-triage = {
      name        = "tollchat-log-triage"
      description = "Reads the errors TollChat's development deployment logged in a day and files one GitHub issue for each new bug."
      effort      = "high"
      web         = false
      github      = local.github_issue_tools.filer
    }
    rate-check = {
      name        = "tollchat-rate-check"
      description = "Checks one toll schedule or driving cost TollChat hardcodes against its publisher and files a GitHub issue when it changed."
      effort      = "high"
      web         = true
      github      = local.github_issue_tools.filer
    }
  }

  environments = {
    tollchat-box-read   = "Self-hosted read sandbox on the factory box for TollChat reviews and docs checks; its proxy holds no push credential."
    tollchat-box-write  = "Self-hosted write sandbox on the factory box for TollChat builds; its proxy pushes to this repository."
    chaos-lab-box-read  = "Self-hosted read sandbox on the factory box for chaos-lab builds."
    chaos-lab-box-write = "Self-hosted write sandbox on the factory box for chaos-lab builds."
  }

  vaults = {
    tollchat-github  = "tollchat-factory-github"
    chaos-lab-github = "chaos-lab-factory-github"
  }
}

resource "anthropic_beta_agent" "factory" {
  for_each = local.agents

  name        = each.value.name
  description = each.value.description
  model       = { id = "claude-sonnet-5-5", effort = each.value.effort }
  system      = trimspace(file("${path.module}/agents/${each.key}.md"))

  mcp_servers = length(each.value.github) == 0 ? null : [
    { url = { name = "github", url = "https://api.githubcopilot.com/mcp/" } },
  ]

  tools = concat(
    [{
      agent_toolset_20260401 = {
        default_config = { permission_policy = "always_allow" }
        configs = [
          { web_fetch = { enabled = each.value.web } },
          { web_search = { enabled = each.value.web } },
        ]
      }
    }],
    length(each.value.github) == 0 ? [] : [{
      mcp_toolset = {
        mcp_server_name = "github"
        default_config  = { enabled = false }
        configs         = [for tool in each.value.github : { name = tool, enabled = true, permission_policy = "always_allow" }]
      }
    }],
  )
}

resource "anthropic_beta_environment" "factory" {
  for_each = local.environments

  name        = each.key
  description = each.value
  config      = { self_hosted = {} }
}

resource "anthropic_beta_vault" "factory" {
  for_each = local.vaults

  display_name = each.value
}

output "lock" {
  description = "The IDs dispatch.py reads from claude-lock.json on the factory-state branch."
  value = {
    resources = merge(
      { for key, agent in anthropic_beta_agent.factory : key => { id = agent.id } },
      { for key, environment in anthropic_beta_environment.factory : key => { id = environment.id } },
      { for key, vault in anthropic_beta_vault.factory : key => { id = vault.id } },
    )
  }
}
