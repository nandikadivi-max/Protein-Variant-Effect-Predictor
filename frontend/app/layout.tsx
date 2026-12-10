import type { Metadata } from "next";
import { Inter, JetBrains_Mono } from "next/font/google";
import { Analytics } from "@vercel/analytics/react";
import "./globals.css";
import { Providers } from "./providers";

const inter = Inter({ subsets: ["latin"], variable: "--font-inter" });
const mono = JetBrains_Mono({ subsets: ["latin"], variable: "--font-mono" });

export const metadata: Metadata = {
  title: "Protein Variant Effect Predictor",
  description:
    "Zero-shot ESM-2 prediction of protein missense variant effects, with 3D structure and clinical annotations.",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en" className={`${inter.variable} ${mono.variable}`}>
      <body className="font-sans">
        <Providers>{children}</Providers>
        {/*
          Page views and referrers only. The useful unknown for this
          project is how people arrive -- a shared link, GitHub, a post --
          which the server logs can't see: they only ever observe the API
          being called from the app's own origin.

          Cookie-free and does not identify visitors, so there is nothing
          here to put behind a consent banner.
        */}
        <Analytics />
      </body>
    </html>
  );
}
