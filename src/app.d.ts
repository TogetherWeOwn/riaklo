declare global {
  namespace App {
    interface Platform {
      env: {
        APP_NAME?: string;
        LEGAL_PREVIEW?: string;
      };
    }
  }
}

export {};
