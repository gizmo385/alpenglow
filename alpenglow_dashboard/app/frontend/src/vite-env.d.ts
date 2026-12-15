/// <reference types="vite/client" />

declare const __BUILD_ID__: string;

declare module "*.module.css" {
  const classes: { readonly [key: string]: string };
  export default classes;
}
