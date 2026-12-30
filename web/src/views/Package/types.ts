/*
 * @Author: ZhaoYing 
 * @Date: 2026-04-14 11:35:01 
 * @Last Modified by: ZhaoYing
 * @Last Modified time: 2026-05-08 16:32:52
 */
export interface Package {
    id: string;
    // Plan name
    name: string | null;
    name_en: string | null;
    // Plan category and tier
    category: "saas_personal" | "commercial_deployment";
    tier_level: number;
    // Plan version
    version: string;
    // Activation status
    status: boolean;
    // Plan price
    price: string | null;
    // Billing cycle
    billing_cycle: "monthly" | "yearly" | "permanent_free" | "local_deployment";
    // Core value proposition
    core_value: string | null;
    core_value_en: string | null;
    // Technical support
    tech_support: string | null;
    tech_support_en: string | null;
    // SLA and compliance
    sla_compliance: string | null;
    sla_compliance_en: string | null;
    // Chat page customization
    page_customization: string | null;
    page_customization_en: string | null;
    // Theme color
    theme_color: string;
    credit_config?: {
      calc_type: 'fixed' | 'ratio'
      fixed_amount?: string | number | null
      ratio?: string | number | null
    } | null;
    quotas: {
      pre_user_memory_write_qps_limit: number | null;
      end_user_memory_limit: number | null;
      // API rate limit in operations per second
      api_ops_rate_limit: number | null;
      // Maximum number of workspaces
      workspace_quota: number | null;
      // Maximum number of skills in the library
      skill_quota: number | null;
      // Maximum number of applications
      app_quota: number | null;
      // Knowledge base storage capacity
      knowledge_capacity_quota: number | null;
      // Maximum number of memory engines
      memory_engine_quota: number | null;
      // Maximum number of end users with stored memories
      end_user_quota: number | null;
      // Maximum number of ontology projects
      ontology_project_quota: number | null;
      // Maximum number of models that can be loaded
      model_quota: number | null;
    },
    created_at: number;
    updated_at: number;
    created_by: string | null;
    updated_by: string | null;
    expired_at?: number | null;
}

export interface ResourcePackTier {
  tier_id: string;
  quota_grants: Record<string, string | number>;
  unit_price: string;
  billing_cycle: string;
  amount?: number;
  credit_amount?: string | number | null;
  duration_multiplier?: number;
}
export interface ResourcePack {
  kind?: 'quota' | 'credit';
  id: string;
  category: string;
  version: string;
  name_zh: string;
  name_en: string;
  description_zh: string;
  description_en: string;
  billing_units: string[];
  tiers: ResourcePackTier[];
  tier_snapshot: ResourcePackTier;
  status: boolean;
  created_at: number;
  updated_at: number;
  created_by: string;
  updated_by: string;
}
export interface ResourceUsageItem {
  used: number;
  limit: number | null;
  percentage: number;
  unit: string;
  per_workspace: {
    workspace_id: string;
    workspace_name: string;
    used: number;
    limit: number;
    percentage: number;
  }[];
}

export interface CartItem {
  pack: ResourcePack
  tier: ResourcePackTier
  quantity: number
  duration: number
}

export interface PackPage<T> {
  items: T[]
  page: { page: number; pagesize: number; total: number; hasnext: boolean }
}

export interface PackInstance {
  id?: string | null
  resource_pack_instance_id?: string | null
  kind?: 'quota' | 'credit'
  name_zh: string
  name_en: string
  quantity: number
  duration_multiplier: number
  billing_cycle?: string
  credit_amount?: string | number | null
  started_at: number
  expired_at?: number | null
}

export interface CreditRecord {
  id: string
  record_type: string
  record_type_label: string
  amount: string | number
  created_at: number
  status: string
  remark: string
  resource_pack_instance_id?: string | null
}
