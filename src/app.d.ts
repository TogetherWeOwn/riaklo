declare global {
  namespace App {
    interface Platform {
      env: {
        APP_NAME?: string;
      };
    }
  }
}

export {};
