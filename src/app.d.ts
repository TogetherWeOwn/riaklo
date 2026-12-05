declare global {
  namespace App {
    interface Platform {
      env: {
        APP_NAME?: string;
        ACCOUNT_SIGNUP_URL?: string;
        BILLING_CATALOG?: string;
        LEGAL_PREVIEW?: string;
        PRICING_PAGE_ENABLED?: string;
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
