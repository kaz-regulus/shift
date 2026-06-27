/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./shift_planner/templates/**/*.html",
    "./frontend/**/*.ts"
  ],
  theme: {
    extend: {}
  },
  plugins: [
    require("@tailwindcss/forms")
  ]
};

