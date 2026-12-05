declare global {
  namespace App {
    interface Locals {
      env: import('#lib/server/support.ts').SupportEnv & {
        APP_NAME?: string;
        ACCOUNT_SIGNUP_URL?: string;
        BILLING_CATALOG?: string;
        LEGAL_PREVIEW?: string;
        LEGAL_DRAFT?: string;
        PRIVACY_EFFECTIVE_DATE?: string;
        PRICING_PAGE_ENABLED?: string;
        PAID_BILLING_ENABLED?: string;
        MEMBER_SUITE?: import('#lib/server/account-suite.ts').AccountSuitePage;
        MEMBER_SESSIONS?: {
          csrf_token: string;
          sessions: {
            id: string;
            device: string;
            created_at: number;
            last_seen_at: number;
            current: boolean;
          }[];
        };
      };
    }
  }
}

export {};
